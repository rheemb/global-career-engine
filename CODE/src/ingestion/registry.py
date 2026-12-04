"""Base Resume Matrix registry (Phase 10).

A filesystem-backed registry of pinned ``(country, domain, version)`` base
resumes. It records the document digest, parser version, and evidence version so
a workflow can pin an exact base version and never silently fall back to the US
template or a mutable "latest".

Idempotent: registering the same document digest for the same key returns the
existing version; a changed document creates a new version. The index is a small
JSON file (``_registry.json``) under the registry root. No database, no network.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from src.ingestion.contracts import (
    BaseProfileKey,
    BaseResumeVersion,
    DomainId,
    base_profile_id,
    canonical_country_code,
)

INDEX_NAME = "_registry.json"


def document_digest(path: str | Path) -> str:
    data = Path(path).read_bytes()
    return "sha256:" + hashlib.sha256(data).hexdigest()


class BaseResumeRegistry:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    # --- index persistence --------------------------------------------------

    def _index_path(self) -> Path:
        return self.root / INDEX_NAME

    def _load(self) -> list[dict[str, Any]]:
        path = self._index_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8") or "[]")
        except (json.JSONDecodeError, TypeError):
            return []
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._index_path().write_text(json.dumps(sorted(rows, key=lambda r: (r["country_code"], r["domain_id"], r["version"])), indent=2), encoding="utf-8")

    @staticmethod
    def _row_to_version(row: dict[str, Any]) -> BaseResumeVersion:
        return BaseResumeVersion(
            profile_id=row["profile_id"],
            key=BaseProfileKey(country_code=row["country_code"], domain_id=row["domain_id"]),
            version=int(row["version"]),
            document_digest=row.get("document_digest", ""),
            evidence_version=row.get("evidence_version", ""),
            parser_version=row.get("parser_version", ""),
            filename=row.get("filename", ""),
            created_at=row.get("created_at", ""),
        )

    # --- operations ---------------------------------------------------------

    def list_versions(self, *, country_code: str = "", domain_id: str = "") -> list[BaseResumeVersion]:
        rows = self._load()
        if country_code:
            code = canonical_country_code(country_code)
            rows = [r for r in rows if r["country_code"] == code]
        if domain_id:
            rows = [r for r in rows if r["domain_id"] == DomainId(domain_id).value]
        return [self._row_to_version(r) for r in rows]

    def resolve(self, country_code: str, domain_id: DomainId | str, version: int | None = None) -> BaseResumeVersion | None:
        key = BaseProfileKey(country_code=country_code, domain_id=domain_id)  # type: ignore[arg-type]
        rows = [r for r in self._load() if r["country_code"] == key.country_code and r["domain_id"] == key.domain_id.value]
        if not rows:
            return None
        if version is not None:
            rows = [r for r in rows if int(r["version"]) == int(version)]
        if not rows:
            return None
        return self._row_to_version(max(rows, key=lambda r: int(r["version"])))

    def register(
        self,
        path: str | Path,
        *,
        country_code: str,
        domain_id: DomainId | str,
        parser_version: str = "document-bridge/v1",
        evidence_version: str = "evidence/v1",
        created_at: str = "",
        filename: str = "",
    ) -> BaseResumeVersion:
        key = BaseProfileKey(country_code=country_code, domain_id=domain_id)  # type: ignore[arg-type]
        digest = document_digest(path)
        rows = self._load()
        for row in rows:
            if row["country_code"] == key.country_code and row["domain_id"] == key.domain_id.value and row.get("document_digest") == digest:
                return self._row_to_version(row)  # idempotent: same bytes -> same version

        existing = [r for r in rows if r["country_code"] == key.country_code and r["domain_id"] == key.domain_id.value]
        version = max((int(r["version"]) for r in existing), default=0) + 1
        profile = base_profile_id(key.country_code, key.domain_id, version)
        row = {
            "profile_id": profile,
            "country_code": key.country_code,
            "domain_id": key.domain_id.value,
            "version": version,
            "document_digest": digest,
            "evidence_version": evidence_version,
            "parser_version": parser_version,
            "filename": filename or Path(path).name,
            "created_at": created_at,
        }
        rows.append(row)
        self._save(rows)
        return self._row_to_version(row)


__all__ = ["INDEX_NAME", "document_digest", "BaseResumeRegistry"]
