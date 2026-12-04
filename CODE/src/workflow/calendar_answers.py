"""Calendar formatting from explicit values and observed widget layout only."""
from datetime import date
import re


def calendar_value(value, order=''):
    text = str(value or '').strip()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
            return date.fromisoformat(text).isoformat()
    except ValueError:
        pass
    match = re.fullmatch(r'(\d{1,2})[/-](\d{1,2})[/-](\d{4})', text)
    if not match:
        return None
    first, second, year = map(int, match.groups())
    # Equal components are unambiguous; otherwise require observed layout.
    if order == 'MDY' or first == second:
        month, day = first, second
    elif order == 'DMY':
        day, month = first, second
    else:
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None
