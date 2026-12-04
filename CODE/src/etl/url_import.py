"""Deterministic URL → job analysis adapter (Phase 3).

Provenance: refactored from
``layoff-pilot/src/layoff_pilot/url_import_agent.py``. It is a thin adapter over
:mod:`etl.jd_extraction`, intended to be called by the shared Phase 5 graph.

Deliberate destination changes:
- the private LangGraph ``fetch → parse → refine → build`` mini-graph is removed
  (one shared workflow, not a second one);
- LLM metadata refinement is removed; the JD text always comes from deterministic
  extraction and no LLM-generated fields are produced;
- the fabricated ``"score": "4.0"`` priority default is removed from
  :meth:`URLJobAnalysis.as_job` — discovery priority is computed by the ETL
  scorer, never invented here.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from src.etl import jd_extraction
from src.etl.models import JDExtractionSnapshot
from src.workflow.domain import JDExtractionMethod, JDExtractionResult, JDExtractionStatus

FetchText = Callable[[str], str]

SKILL_TERMS = (
    "python", "sql", "spark", "aws", "azure", "gcp", "snowflake", "databricks", "airflow",
    "tableau", "power bi", "machine learning", "statistics", "data science", "data engineering",
    "etl", "elt", "pipeline", "analytics", "scala", "java", "r", "pyspark", "hadoop",
)

_LEGACY_SOURCE_BY_METHOD = {
    JDExtractionMethod.JSON_LD: "jobposting_jsonld",
    JDExtractionMethod.EMBEDDED_DATA: "ashby_appdata",
    JDExtractionMethod.BROWSER: "browser_html",
}

_SUBDOMAIN_PREFIXES = ("www", "careers", "jobs", "job", "boards", "job-boards", "apply", "en")


def _legacy_source(extraction: JDExtractionResult) -> str:
    if extraction.source.ats == "workday" and extraction.method == JDExtractionMethod.ATS_API:
        return "workday_cxs"
    method_source = _LEGACY_SOURCE_BY_METHOD.get(extraction.method)
    if method_source:
        return method_source
    if extraction.method == JDExtractionMethod.HTML and extraction.status in {
        JDExtractionStatus.SUCCESS,
        JDExtractionStatus.PARTIAL,
    }:
        return "html_text"
    return "url_fallback"


def guess_company_from_url(url: str) -> str:
    """Derive a display company name from a URL host (deterministic, no network).

    Used only as a fallback when structured extraction supplies no company. For a
    Workday host the tenant label (e.g. ``visa.wd5.myworkdayjobs.com`` → ``Visa``)
    is used; otherwise the registrable label is used.
    """
    host = urlsplit(str(url or "")).netloc.lower().split(":")[0]
    if not host:
        return ""
    if "myworkdayjobs.com" in host:
        label = host.split(".")[0]
    else:
        labels = [part for part in host.split(".") if part]
        while len(labels) > 2 and labels[0] in _SUBDOMAIN_PREFIXES:
            labels = labels[1:]
        label = labels[-2] if len(labels) >= 2 else (labels[0] if labels else "")
    return label.replace("-", " ").strip().title()


def _extract_skills(text: str) -> tuple[str, ...]:
    lower = (text or "").lower()
    return tuple(term for term in SKILL_TERMS if re.search(rf"\b{re.escape(term)}\b", lower))[:12]


@dataclass(frozen=True)
class URLJobAnalysis:
    url: str
    company: str
    title: str
    jd_text: str
    skills: tuple[str, ...]
    source: str
    confidence: float
    warnings: tuple[str, ...] = ()
    engine: str = "deterministic"
    nodes: tuple[str, ...] = ("fetch", "parse")
    extraction_status: str = ""
    resolved_url: str = ""
    diagnostics: tuple[str, ...] = ()
    raw_snapshot_ref: str = ""

    def as_job(self) -> dict[str, Any]:
        """Project to a raw job row. No fabricated priority default is injected."""
        return {
            "company": self.company,
            "title": self.title,
            "url": self.resolved_url or self.url,
            "original_url": self.url,
            "resolved_url": self.resolved_url or self.url,
            "canonical_url": __import__("src.etl.intake",fromlist=["canonicalize_url"]).canonicalize_url(self.resolved_url or self.url),
            "apply_url": self.url,
            "score": "",
            "source": "manual_url",
            "job_description": self.jd_text,
            "skills": list(self.skills),
        }


class UrlImporter:
    """Deterministic single-URL analysis over :func:`etl.jd_extraction.extract_jd`."""

    def __init__(
        self,
        fetcher: FetchText | None = None,
        browser_fetcher: FetchText | None = None,
        options: jd_extraction.ExtractionOptions | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.browser_fetcher = browser_fetcher
        self.options = options

    def analyze(self, url: str) -> URLJobAnalysis:
        extraction = jd_extraction.extract_jd(
            url,
            fetcher=self.fetcher,
            browser_fetcher=self.browser_fetcher,
            options=self.options,
        )
        return self._analysis_from_extraction(extraction, url)

    def _analysis_from_extraction(self, extraction: JDExtractionResult, url: str) -> URLJobAnalysis:
        usable = extraction.status in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL}
        jd_text = extraction.content.plain_text if usable else ""
        company = extraction.content.company
        if extraction.source.ats == "workday":
            company = guess_company_from_url(url) or company
        company = company or guess_company_from_url(url)
        title = extraction.content.title
        notes = tuple(d.reason for d in extraction.diagnostics if d.reason and d.reason != "ok")
        return URLJobAnalysis(
            url=url,
            company=company,
            title=title,
            jd_text=jd_text,
            skills=_extract_skills(jd_text),
            source=_legacy_source(extraction),
            confidence=extraction.confidence,
            warnings=notes,
            extraction_status=extraction.status.value,
            resolved_url=extraction.source.resolved_url,
            diagnostics=notes,
            raw_snapshot_ref=extraction.source_hash,
        )


def snapshot_from_extraction(extraction: JDExtractionResult) -> JDExtractionSnapshot:
    """Build the traceability snapshot the ETL pipeline persists in DuckDB."""
    text = extraction.content.plain_text or ""
    return JDExtractionSnapshot(
        extraction_id=extraction.extraction_id,
        original_url=extraction.source.original_url,
        resolved_url=extraction.source.resolved_url,
        ats=extraction.source.ats,
        status=extraction.status.value,
        method=extraction.method.value,
        source_hash=extraction.source_hash,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text_length=len(text),
        diagnostics_count=len(extraction.diagnostics),
        retryable=any(d.retryable for d in extraction.diagnostics),
        raw_artifact_ref=extraction.raw_artifact_ref,
        captured_at=extraction.extracted_at,
    )


def analysis_payload(analysis: URLJobAnalysis) -> dict[str, Any]:
    payload = asdict(analysis)
    payload["skills"] = list(analysis.skills)
    payload["warnings"] = list(analysis.warnings)
    payload["nodes"] = list(analysis.nodes)
    payload["diagnostics"] = list(analysis.diagnostics)
    return payload


__all__ = [
    "FetchText",
    "SKILL_TERMS",
    "URLJobAnalysis",
    "UrlImporter",
    "guess_company_from_url",
    "snapshot_from_extraction",
    "analysis_payload",
]
