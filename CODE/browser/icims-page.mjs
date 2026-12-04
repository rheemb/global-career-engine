import { approvedResumeInput, inspectOwnedNativeForm } from './lever-page.mjs';

export function isIcimsHost(url) {
  try {
    const host = new URL(url).hostname.toLowerCase().replace(/\.$/, '');
    return host === 'icims.com' || host.endsWith('.icims.com');
  } catch {
    return false;
  }
}

export function observedIcimsUrl(page) {
  return page.frames().find(frame => isIcimsHost(frame.url()))?.url() || '';
}

export function fenceUnverifiedIcims(context, onBlocked) {
  return context.route(url => isIcimsHost(url.href), route => {
    onBlocked(route.request().url());
    return route.abort();
  });
}

export function icimsRoute(url) {
  const match = /^https:\/\/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.icims\.com)\/jobs\/([0-9]{1,20})\/([a-zA-Z0-9_-]{1,160})\/(job|apply|review|confirmation|login|register)(?:\?mode=(job|apply))?$/.exec(url);
  if (!match || match[0] !== url) return null;
  const [, tenant, requisition, slug, stage, mode] = match;
  if (mode && mode !== stage) return null;
  return { tenant, requisition, slug, stage: stage === 'job' ? 'posting' : stage };
}

function samePosting(route, expected) {
  return route && expected && route.tenant === expected.tenant &&
    route.requisition === expected.requisition && route.slug === expected.slug;
}

function refuse(code, message) {
  throw Object.assign(new Error(message), { code });
}

export async function guardIcims(context, page, url) {
  const target = icimsRoute(url);
  if (!target || !['posting', 'apply', 'confirmation'].includes(target.stage)) {
    refuse('icims_destination_unverified', 'an exact supported hosted iCIMS route is required');
  }
  let pendingUrl = '';
  let verifiedUrl = '';
  let failure = '';
  await context.routeWebSocket('**/*', socket => socket.close());
  await context.route('**/*', async route => {
    const request = route.request();
    if (!pendingUrl || request.url() !== pendingUrl || request.method() !== 'GET' ||
        !request.isNavigationRequest() || request.frame() !== page.mainFrame()) return route.abort();
    pendingUrl = '';
    try {
      // Playwright browser routing alone does not intercept each hop of a redirected request.
      const response = await route.fetch({ maxRedirects: 0, maxRetries: 0 });
      const type = response.headers()['content-type'] || '';
      if (response.status() !== 200 || !/^text\/html(?:;|$)/i.test(type)) {
        failure = 'icims_navigation_unverified';
        return route.abort();
      }
      await route.fulfill({ status: 200, body: await response.body(), headers: {
        'content-type': type,
        'content-security-policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'",
      } });
      verifiedUrl = request.url();
    } catch {
      failure = 'icims_navigation_unverified';
      return route.abort();
    }
  });
  async function navigate(destination, timeout) {
    const next = icimsRoute(destination);
    if (!samePosting(next, target) || pendingUrl) {
      refuse('icims_destination_unverified', 'the exact tenant and posting must remain unchanged');
    }
    pendingUrl = destination;
    verifiedUrl = '';
    failure = '';
    try {
      await page.goto(destination, { waitUntil: 'domcontentloaded', timeout });
    } catch (error) {
      if (failure) refuse(failure, 'a redirect or unsupported response requires manual review');
      throw error;
    } finally {
      pendingUrl = '';
    }
  }
  return { target, navigate, verifiedUrl: () => verifiedUrl };
}

async function inspect(session, action) {
  const url = session.page.url();
  const route = icimsRoute(url);
  if (!samePosting(route, session.icimsTarget?.target) || url !== session.icimsTarget.verifiedUrl()) {
    return { url, kind: 'unknown' };
  }
  return session.page.evaluate(inspectOwnedNativeForm, {
    stage: route.stage, applyPath: `/jobs/${route.requisition}/${route.slug}/apply`,
    icimsRequisition: route.requisition, verifiedUrl: url, action,
  });
}

export function observeIcims(session) {
  return inspect(session);
}

export async function enterIcims(session, params) {
  const snapshot = await inspect(session);
  if (snapshot.kind !== 'posting' || snapshot.url !== params.url || snapshot.entry_url !== params.entry_url) {
    refuse('icims_entry_changed', 'the owned Apply link changed');
  }
  await session.icimsTarget.navigate(snapshot.entry_url);
  return { opened: true };
}

async function commitIcims(session, action) {
  const result = await inspect(session, action);
  if (!result.acted) refuse(result.code || 'icims_field_changed', result.reason || 'the owned application changed');
  return result;
}

export function fillIcims(session, params) {
  return commitIcims(session, params);
}

export async function attachIcims(session, params) {
  if (!session.icimsTarget) refuse('icims_destination_unverified', 'an owned form is required for attachment');
  await commitIcims(session, { url: params.url, form_id: params.form_id, field: params.field,
    upload: approvedResumeInput(params, 'icims') });
  const observed = await inspect(session);
  const attached = observed.form_id === params.form_id
    ? observed.fields?.find(item => item.field_id === params.field.field_id) : null;
  return { attached_digest: attached?.attachment_digest, filename: attached?.value };
}
