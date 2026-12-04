"""Synthetic real PDF fixtures for Passport document-boundary tests.

The files were generated from synthetic HTML with Chromium's print-to-PDF path;
they contain no personal data. Keeping the bytes fixed makes the Node bridge
test deterministic without launching a browser during every test.
"""
from __future__ import annotations

from pathlib import Path

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def synthetic_resume_pdf() -> bytes:
    return (_FIXTURES / "passport_synthetic_resume.pdf").read_bytes()


def hostile_pdf() -> bytes:
    return (_FIXTURES / "passport_hostile.pdf").read_bytes()
