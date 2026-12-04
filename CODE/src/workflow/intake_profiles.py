"""Country-scoped immutable registered base selection; no latest-version fallback."""
from pathlib import Path
from src.ingestion.registry import BaseResumeRegistry, document_digest
from src.workflow.intake_coordinator import IntakeValidation, IntakeConflict, country_code


def roots():
    from src.workflow.artifacts import _registry_roots
    return _registry_roots()


def eligible(country):
    code=country_code(country)
    if not code:return []
    result=[]
    for root in roots():
        for version in BaseResumeRegistry(root).list_versions(country_code=code):
            result.append({'profile_id':version.profile_id,'country_code':version.key.country_code,'domain':version.key.domain_id.value,'version':version.version,'document_digest':version.document_digest,'parser_version':version.parser_version,'evidence_version':version.evidence_version,'filename':version.filename})
    return sorted(result,key=lambda v:(v['domain'],-v['version']))


def binding_for(options, country, *, required=False):
    selected=str(options.get('base_profile_id') or options.get('profile_id') or '')
    if not selected:
        if required:raise IntakeValidation('profile_required','Select a registered base profile for this destination. Upload one in Resumes if none is available.')
        return {}
    choices=[p for p in eligible(country) if p['profile_id']==selected]
    if not choices:raise IntakeValidation('profile_incompatible','This registered profile is unavailable for the selected destination. Choose a compatible profile or upload one in Resumes.')
    selected_domain=str(options.get('target_domain') or options.get('profile_domain') or '')
    binding=choices[0]
    if selected_domain and selected_domain!=binding['domain']:raise IntakeConflict('profile_domain_conflict','Selected profile and domain do not match.')
    version=options.get('base_version')
    if version is not None and str(version)!=str(binding['version']):raise IntakeConflict('base_version_conflict','Select the exact registered base version shown in the preview.')
    path=resolve_pin(binding)
    if not path:raise IntakeValidation('profile_unavailable','The registered document is missing or changed. Re-upload it as a new version before starting.')
    return binding


def resolve_pin(binding):
    for root in roots():
        registry=BaseResumeRegistry(root)
        version=registry.resolve(binding.get('country_code',''),binding.get('domain',''),binding.get('version'))
        if version is None or version.profile_id!=binding.get('profile_id'):continue
        if version.document_digest!=binding.get('document_digest'):continue
        path=Path(version.filename)
        if not path.is_absolute():path=Path(root)/path
        # Never glob for a replacement or select a mutable latest document.
        if path.is_file() and document_digest(path)==version.document_digest:return path
    return None


def workflow_base(workflow, country, domain):
    binding=getattr(workflow,'intake_profile_binding',{})
    if binding:return resolve_pin(binding)
    from src.workflow.artifacts import resolve_base_resume
    return resolve_base_resume(country,domain)
