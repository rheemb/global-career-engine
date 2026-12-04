"""Discovery providers (stage-2 §2.1)."""

from src.etl.discovery.providers.base import DiscoveryHit, DiscoveryProvider, hits_from_job_records
from src.etl.discovery.providers.brave_p import BraveXrayProvider
from src.etl.discovery.providers.jobspy_p import JobSpyDiscoveryProvider, build_jobspy_request
from src.etl.discovery.providers.serpapi_p import SerpApiProvider

__all__ = [
    "DiscoveryHit",
    "DiscoveryProvider",
    "BraveXrayProvider",
    "SerpApiProvider",
    "JobSpyDiscoveryProvider",
    "build_jobspy_request",
    "hits_from_job_records",
]
