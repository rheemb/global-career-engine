// Require a canonicalizable HTTPS authority before WHATWG normalization.
export function parseWorkdayTenantUrl(value) {
  const raw = String(value || '');
  if (/[\u0000-\u0020\u007f\s\\]/u.test(raw)) return null;
  const authority = /^https:\/\/([^/?#]+)/i.exec(raw)?.[1];
  const match = /^([a-z0-9.-]+)(?::([0-9]+))?$/i.exec(authority || '');
  if (!match || (match[2] && ![80, 443].includes(Number(match[2])))) return null;
  const host = match[1].toLowerCase();
  if (host.length > 253 || !host.endsWith('.myworkdayjobs.com')) return null;
  if (host.split('.').some(label => label.startsWith('xn--') ||
      !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))) return null;
  return new URL(raw);
}

// Presentation aliases for candidate-home navigation, not application clearance.
// Authentication, expected account ownership and exact target rows are checked separately.
function applicationsHomeIdentity(value) {
  try {
    const raw=String(value||'');
    if(/%2f|%5c|%2e/i.test(raw.split(/[?#]/,1)[0]))return null;
    const url = parseWorkdayTenantUrl(raw);
    if (!url) return null;
    const parts=decodeURIComponent(url.pathname).replace(/\/$/,'').split('/').slice(1);
    if(parts.length===3&&/^[a-z]{2}-[a-z]{2}$/i.test(parts[0]))parts.shift();
    if(parts.length!==2||!parts[0]||parts[1].toLowerCase()!=='userhome'||parts.some(p=>p==='.'||p==='..'||p.includes('\\')))return null;
    return url.origin.toLowerCase()+'|'+parts[0].toLowerCase();
  }catch{return null;}
}

export function sameWorkdayApplicationsHome(expected,actual) {
  const identity=applicationsHomeIdentity(expected);
  return !!identity&&identity===applicationsHomeIdentity(actual);
}

function workdayPostingIdentity(value) {
  const raw = String(value || '');
  if (/%2f|%5c|%2e/i.test(raw.split(/[?#]/, 1)[0])) return null;
  const url = parseWorkdayTenantUrl(raw);
  if (!url || url.port) return null;
  const parts = decodeURIComponent(url.pathname).replace(/^\/|\/$/g, '').toLowerCase().split('/');
  if (parts.some(part => !part || /[\\\\\/]|%2f|%5c|%2e/i.test(part))) return null;
  if (/^[a-z]{2}-[a-z]{2}$/.test(parts[0])) parts.shift();
  if (parts[1] !== 'job' || parts.filter(part => part === 'job').length !== 1) return null;
  const apply = parts.indexOf('apply', 2);
  const posting = apply === -1 ? parts.slice(2) : parts.slice(2, apply);
  const step = apply === -1 ? [] : parts.slice(apply);
  if (posting.length < 1 || posting.length > 2 || step.length > 2
      || (step.length === 2 && !['applymanually', 'myinformation', 'myexperience', 'applicationquestions',
                                'voluntarydisclosures', 'selfidentification', 'review'].includes(step[1]))) return null;
  return {host: url.host, site: parts[0], slug: posting.at(-1),
    location: posting.length === 2 ? posting[0].replaceAll(',', '') : '', active: step.length > 0};
}

export function matchesWorkdayOwnerApplication(expectedUrl, currentUrl, capturedFrame, effectiveMainFrame) {
  if (capturedFrame !== 'main' || effectiveMainFrame !== true) return false;
  try {
    const expected = workdayPostingIdentity(expectedUrl);
    const current = workdayPostingIdentity(currentUrl);
    return !!expected && !!current?.active && current.host === expected.host && current.site === expected.site
      && current.slug === expected.slug && (!current.location || !expected.location || current.location === expected.location);
  } catch {
    return false;
  }
}
