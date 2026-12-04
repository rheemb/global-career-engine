"""Extract evidence-backed work-history rows from a registered DOCX resume.

Unrecognized layout returns no rows: no employer/title/date is guessed.
"""
from __future__ import annotations

import re
import hashlib
from datetime import datetime
from pathlib import Path

from docx import Document

from src.workflow.domain import EmploymentEntry, HistoryFactSource

_DATES = re.compile(r'([A-Za-z]{3})\s+(20\d{2})\s*[-–—\ufffd]\s*(?:(Present)|([A-Za-z]{3})\s+(20\d{2}))\s*$', re.I)
_HEADERS = {'PROFESSIONAL EXPERIENCE', 'WORK EXPERIENCE', 'EMPLOYMENT HISTORY'}
_END = {'EDUCATION', 'CERTIFICATIONS', 'PROJECTS', 'TECHNICAL SKILLS'}


def employment_from_docx(path: str | Path) -> list[EmploymentEntry]:
    path = Path(path)
    digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
    lines = [p.text.strip() for p in Document(str(path)).paragraphs if p.text.strip()]
    start = next((i + 1 for i, line in enumerate(lines) if line.upper() in _HEADERS), None)
    if start is None:
        return []
    end = next((i for i in range(start, len(lines)) if lines[i].upper() in _END), len(lines))
    section = lines[start:end]
    headers = [(i, _DATES.search(line)) for i, line in enumerate(section)]
    headers = [(i, match) for i, match in headers if match is not None]
    result: list[EmploymentEntry] = []
    for n, (index, match) in enumerate(headers):
        if index < 1 or (n and index <= headers[n - 1][0] + 1):
            return []
        company_line = section[index - 1].split('\t')
        company = company_line[0].strip()
        title = section[index][:match.start()].strip()
        start_date = datetime.strptime(f'{match[1]} {match[2]}', '%b %Y').strftime('%m/%Y')
        end_date = '' if match[3] else datetime.strptime(f'{match[4]} {match[5]}', '%b %Y').strftime('%m/%Y')
        next_company = headers[n + 1][0] - 1 if n + 1 < len(headers) else len(section)
        bullets = section[index + 1:next_company]
        if not company or not title or not bullets:
            return []
        quotes = {'employer': section[index - 1], 'title': section[index],
                  'start_date': section[index], 'summary': '\n'.join(bullets)}
        if len(company_line) > 1:
            quotes['location'] = section[index - 1]
        if match[3]:
            quotes['is_current'] = section[index]
        else:
            quotes['end_date'] = section[index]
        provenance = {key: HistoryFactSource(source_ref=path.name, source_digest=digest,
                         source_version=digest[7:19], source_quote=quote) for key, quote in quotes.items()}
        result.append(EmploymentEntry(employer=company, title=title,
                                       start_date=start_date, end_date=end_date,
                                       location=company_line[-1].strip() if len(company_line) > 1 else '',
                                       summary='\n'.join('• ' + bullet for bullet in bullets),
                                       is_current=True if match[3] else None, provenance=provenance))
    return result
