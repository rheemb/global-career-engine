"""The ONE workflow service factory (W9, audit H2).

Provenance: consolidates the three copies that existed before W9 —
``ui_server._default_service_factory`` (UI), ``worker._service_for_store`` /
``_service_for_workflow`` / ``_service_for_command`` (worker), and
``telegram_ingest._service_for_store`` (poller). The rich tailoring wiring
(profile → evidence → template → LLM → graph) now lives exactly once, here;
``ui_server`` and ``worker`` keep two-line adapters so tests and operators see
no import or behavior change (doc 07 §Sequencing rules: public behavior
unchanged).

Composition rules (all preserved verbatim from the consolidated copies):
- rich service when a matching base resume exists for the job's country/domain
  (``WorkflowService.with_alignment``), else the plain graph (``basic``);
- any rich-path failure falls back to the basic graph — logged, never silent;
- the store is the single durable authority; the factory never mutates state.

Command-type reconstruction (``START_URL_WORKFLOW`` etc.) stays in
``worker._service_for_command``: it routes through ``job_service`` for URL
commands, so the ``ui_server._default_service_factory`` seam tests and
operators patch keeps working.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from src.workflow.service import WorkflowService

logger = logging.getLogger("workflow.bootstrap")


def basic_service(store: Any, *, jd_url: str = "", fetcher: Any = None, browser_fetcher: Any = None) -> WorkflowService:
    """Plain graph without the alignment/tailoring extras (was ``basic_factory``)."""
    from src.etl.jd_extraction import default_browser_fetcher
    from src.workflow.graph import build_workflow_nodes

    nodes = build_workflow_nodes(
        jd_url=jd_url,
        fetcher=fetcher,
        browser_fetcher=browser_fetcher if browser_fetcher is not None else default_browser_fetcher,
    )
    return WorkflowService(nodes, store=store)


def job_service(
    store: Any,
    approval_service: Any,
    job: Any,
    *,
    fetcher: Any = None,
) -> WorkflowService:
    """The rich tailoring service for one job dict, with honest fallbacks.

    Exactly the former ``ui_server._default_service_factory`` body, lifted
    verbatim; every other call site now routes through this function.
    """
    job = job or {}
    binding = job.get("intake_profile_binding") or {}
    country = str(job.get("destination_country_code") or job.get("target_country") or "US").strip().upper()
    if country == "UK":
        country = "GB"
    else:
        # A full-name destination (e.g. ``NETHERLANDS`` from a discovery/Telegram
        # intake) must resolve like its ISO code — otherwise the base-resume
        # registry misses by one alias and tailoring silently falls back to the
        # disabled basic graph. Registry keys are always canonical two-letter
        # codes; leverage the same canonicalizer the registry validates with,
        # plus the jobspy location names already used at intake.
        try:
            from src.ingestion.contracts import canonical_country_code

            canonical = canonical_country_code(country)
        except ValueError:
            canonical = ""
            # Full country names (e.g. ``NETHERLANDS``) arrive verbatim from
            # discovery/Telegram intake; map them through the jobspy location
            # table (name → ISO code) before giving up.
            try:
                from src.etl.vendor.jobspy.model import Country as _JobspyCountry

                for country_def in _JobspyCountry:
                    names = [str(part).lower() for part in country_def.value]
                    if country.lower() in names:
                        iso = str(country_def.value[1]).split(":")[0]
                        if len(iso) == 2 and iso.isalpha():
                            canonical = iso.upper()
                            break
            except Exception:  # noqa: BLE001 - normalization is opportunistic
                canonical = ""
        if canonical and canonical != country:
            country = canonical
    try:
        from src.agents.llm import build_llm
        from src.agents.profile_selection import (
            available_base_resume_domains,
            select_profile,
        )
        from src.agents.resume_tailoring import STRATEGY_DETERMINISTIC, STRATEGY_MODEL
        from src.etl.jd_extraction import default_browser_fetcher
        from src.ingestion.candidate_evidence import extract_candidate_evidence, profile_and_evidence_from_resume
        from src.ingestion.country_templates import get_country_template
        from src.ingestion.resume_source import load_resume_sections
        from src.workflow.artifacts import resolve_base_resume

        available_domains = [binding["domain"]] if binding else available_base_resume_domains()
        override_domain = str(binding.get("domain") or job.get("target_domain") or job.get("selected_profile_domain") or "").strip()
        selection = select_profile(
            available_domains=available_domains,
            override_domain=override_domain,
        )
        domain = selection.domain
        if not domain:
            return basic_service(store, jd_url=str(job.get("url") or ""), fetcher=fetcher)

        from src.workflow.intake_profiles import resolve_pin
        base_path = resolve_pin(binding) if binding else resolve_base_resume(country, domain)
        if base_path is None and binding:
            raise ValueError("Pinned base document is missing or changed; register a new version.")
        if base_path is None:
            return basic_service(store, jd_url=str(job.get("url") or ""), fetcher=fetcher)
        sections, existing_resume, _path = load_resume_sections(country, resume_path=base_path)
        if not existing_resume.strip():
            return basic_service(store, jd_url=str(job.get("url") or ""), fetcher=fetcher)
        profile, evidence = profile_and_evidence_from_resume(country, resume_path=base_path, approved_by="ui-base-resume", verify=True)
        from src.workflow.passport import guard_implicit_verification
        legacy_evidence = extract_candidate_evidence(existing_resume, source_document=base_path.name)
        evidence = guard_implicit_verification(store, evidence, legacy_evidence=legacy_evidence)
        template = get_country_template(job.get("target_country") or country)
        model = build_llm()
        strategy = STRATEGY_MODEL if model is not None else STRATEGY_DETERMINISTIC
        return WorkflowService.with_alignment(
            jd_url=str(job.get("url") or ""),
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=existing_resume,
            existing_sections=sections,
            candidate_evidence=evidence,
            model=model,
            strategy=strategy,
            store=store,
            approval_service=approval_service,
            base_resume_path=base_path,
            fetcher=fetcher,
            browser_fetcher=default_browser_fetcher,
            available_domains=available_domains,
            override_domain=override_domain,
            preferred_domain=domain,
            profile_country=country,
        )
    except Exception as exc:  # noqa: BLE001 - preserve legacy fallback, fail closed for explicit pins
        if binding:raise
        print(f"[bootstrap] tailoring service unavailable, using basic graph: {exc}")
        return basic_service(store, jd_url=str(job.get("url") or ""), fetcher=fetcher)


def default_service_factory(
    store: Any,
    approval_service: Any,
    fetcher: Any = None,
) -> Callable[[Any], WorkflowService]:
    """Factory form used by ``build_ui_workflow_context`` (was ui_server's)."""

    def factory(job: Any) -> WorkflowService:
        return job_service(store, approval_service, job, fetcher=fetcher)

    return factory


def service_for_store(store: Any) -> WorkflowService:
    """Minimal shared-graph service (was ``worker._service_for_store`` / poller copy)."""
    from src.workflow.graph import build_workflow_nodes

    return WorkflowService(build_workflow_nodes(jd_url=""), store=store)


def start_discovery_scheduler_if_enabled(
    store: Any,
    *,
    scheduler_factory: Callable[..., Any] | None = None,
) -> bool:
    """Register the daily discovery scheduler daemon (stage-6 §2.2).

    Starts nothing unless the owner's env master switch
    ``GCE_ENABLE_DISCOVERY`` AND the ``discovery.enabled`` setting are both
    on — an invalid schedule or a disabled setting logs why and returns
    ``False`` without starting a thread (tests and the default deployment
    are unaffected). On success logs the startup line::

        [discovery] scheduler enabled · daily 07:00 · backfill=<bool>

    ``scheduler_factory`` is a test seam (defaults to ``DiscoveryScheduler``).
    """
    from src.workflow.discovery_scheduler import DiscoveryScheduler, scheduler_enabled

    if not scheduler_enabled():
        return False
    factory = scheduler_factory or DiscoveryScheduler
    scheduler = factory(store)
    if not getattr(scheduler, "enabled", False):
        logger.info("[discovery] scheduler not started (disabled or invalid schedule)")
        return False
    try:
        backfill = bool(scheduler.backfill_due())
    except Exception:  # noqa: BLE001 - boot must not fail on a store hiccup
        backfill = True
    scheduler.start_background()
    logger.info(
        "[discovery] scheduler enabled · %s · backfill=%s",
        getattr(scheduler, "schedule_label", "?"),
        backfill,
    )
    return True


def start_autopilot_scheduler_if_enabled(
    store: Any,
    *,
    scheduler_factory: Callable[..., Any] | None = None,
) -> bool:
    """Register the nightly autopilot scheduler daemon (W21, plan doc 12 §2).

    Same two-key gating contract as discovery: the owner's env master switch
    ``GCE_AUTOPILOT_ENABLED`` AND the ``autopilot.enabled`` setting must both
    be on, otherwise nothing starts (tests and the default deployment are
    unaffected). An invalid schedule logs why and returns ``False``. On
    success logs the startup line::

        [autopilot] scheduler enabled · daily 02:00 · dry_run=<bool>

    ``scheduler_factory`` is a test seam (defaults to ``AutopilotScheduler``).
    """
    from src.workflow.autopilot import AutopilotScheduler, autopilot_enabled

    settings = load_autopilot_settings_safe()
    if not autopilot_enabled(settings):
        return False
    factory = scheduler_factory or AutopilotScheduler
    scheduler = factory(store)
    if not getattr(scheduler, "enabled", False):
        logger.info("[autopilot] scheduler not started (disabled or invalid schedule)")
        return False
    try:
        backfill = bool(scheduler.backfill_due())
    except Exception:  # noqa: BLE001 - boot must not fail on a store hiccup
        backfill = True
    scheduler.start_background()
    logger.info(
        "[autopilot] scheduler enabled · daily %s · dry_run=%s",
        getattr(scheduler, "schedule_label", "?"),
        bool(settings.get("dry_run", True)),
    )
    return True


def load_autopilot_settings_safe() -> dict[str, Any]:
    """Autopilot settings that never break a boot (broken file reads as defaults)."""
    try:
        from src.workflow.autopilot import load_autopilot_settings

        return load_autopilot_settings()
    except Exception:  # noqa: BLE001
        from src.workflow.autopilot import DEFAULTS

        return dict(DEFAULTS)


__all__ = [
    "basic_service",
    "start_autopilot_scheduler_if_enabled",
    "job_service",
    "default_service_factory",
    "service_for_store",
    "start_discovery_scheduler_if_enabled",
]
