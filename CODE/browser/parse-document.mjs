/**
 * parse-document.mjs — bounded PDF/DOCX -> structured JSON bridge (Phase 10).
 *
 * Contract (consumed by src/ingestion/document_bridge.py):
 *   node parse-document.mjs --path <file> [--request <id>]
 * prints ONE JSON line:
 *   { schema_version, request_id, ok, document: {...}, error, diagnostics }
 *
 * Uses pdf-parse for PDFs and mammoth for DOCX. Never throws: failures are a
 * JSON { ok: false, error }. Real page numbers are only emitted when the parser
 * provides them; otherwise page is null (never invented).
 */

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

function parseArgs(argv) {
  const args = { path: '', request: '' };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--path') args.path = argv[i + 1] || '';
    else if (argv[i] === '--request') args.request = argv[i + 1] || '';
  }
  return args;
}

function print(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function digest(buf) {
  return 'sha256:' + crypto.createHash('sha256').update(buf).digest('hex');
}

async function parsePdf(absPath) {
  const { default: pdf } = await import('pdf-parse');
  const buf = fs.readFileSync(absPath);
  const data = await pdf(buf);
  const text = (data.text || '').trim();
  return { sections: {}, plain_text: text };
}

async function parseDocx(absPath) {
  const mammoth = await import('mammoth');
  const result = await mammoth.extractRawText({ path: absPath });
  const text = (result.value || '').trim();
  return { sections: {}, plain_text: text };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const requestId = args.request || '';
  if (!args.path) {
    print({ schema_version: 1, request_id: requestId, ok: false, error: 'missing --path' });
    return;
  }
  const absPath = path.resolve(args.path);
  if (!fs.existsSync(absPath)) {
    print({ schema_version: 1, request_id: requestId, ok: false, error: 'file not found' });
    return;
  }
  const ext = path.extname(absPath).toLowerCase();
  const format = ext === '.pdf' ? 'pdf' : ext === '.docx' ? 'docx' : '';
  if (!format) {
    print({ schema_version: 1, request_id: requestId, ok: false, error: 'unsupported format (expected .pdf or .docx)' });
    return;
  }
  try {
    const buf = fs.readFileSync(absPath);
    const parsed = format === 'pdf' ? await parsePdf(absPath) : await parseDocx(absPath);
    if (!parsed.plain_text) {
      print({ schema_version: 1, request_id: requestId, ok: false, error: 'no text extracted (empty or image-only file)' });
      return;
    }
    print({
      schema_version: 1,
      request_id: requestId,
      ok: true,
      document: {
        schema_version: 1,
        document_id: 'doc:' + path.basename(absPath) + ':' + digest(buf).slice(7, 19),
        source_filename: path.basename(absPath),
        source_format: format,
        document_digest: digest(buf),
        parser_version: format === 'pdf' ? 'pdf-parse/v1' : 'mammoth/v1',
        sections: parsed.sections,
        plain_text: parsed.plain_text,
        parsed_at: new Date().toISOString(),
        diagnostics: [{ attempt: 1, method: format === 'pdf' ? 'pdf_parse' : 'mammoth', ok: true, reason: 'ok', retryable: false }],
      },
    });
  } catch (error) {
    print({ schema_version: 1, request_id: requestId, ok: false, error: error && error.message ? error.message : String(error) });
  }
}

main();
