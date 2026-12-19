"""Memory store abstraction.

Agents only ever talk to the ``MemoryStore`` protocol. Version 1 ships a
local implementation with a structured scope index; ``handoff.meko`` maps
the same operations onto Meko (datapacks, private-to-shared memory
promotion, shared knowledge, artifacts and decision traces) for the live
integration step. No live Meko writes happen in this version.

Scoped search filters by client/project and topic *before* relevance
scoring, using the scope index, so a query for one client never sweeps --
or leaks -- another client's memory. Search returns only *recallable*
records -- shared, verified, active, inside their validity window and
above the confidence threshold (see ``handoff.trust``) -- unless the
caller explicitly asks to include private drafts or untrusted records
for audit/ablation. Agents never do either.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional, Protocol

from .models import MemoryRecord, ensure_id_counter_above, new_id, tokenize


class MemoryStore(Protocol):
    """The shared-memory operations every backend must provide."""

    def add(self, record: MemoryRecord) -> MemoryRecord: ...

    def get(self, record_id: str) -> Optional[MemoryRecord]: ...

    def list(self, kind: Optional[str] = None) -> list[MemoryRecord]: ...

    def search(
        self,
        query: str,
        kinds: Iterable[str],
        limit: int = 10,
        scope_project: Optional[str] = None,
        scope_topic: Optional[str] = None,
        include_private: bool = False,
        include_untrusted: bool = False,
    ) -> list[tuple[MemoryRecord, float]]:
        """Return (record, relevance) pairs, most relevant first.

        Scope filters apply before relevance: a record outside the
        requested client/project or topic is never scored or returned.
        Superseded, quarantined, expired and low-confidence records are
        excluded unless ``include_untrusted`` is set (audit/ablation).
        """
        ...

    def get_evidence(self, pointer: str) -> Optional[str]:
        """Return the verbatim evidence behind a record pointer, if any."""
        ...


class LocalMemoryStore:
    """In-memory store with a scope index and optional JSON persistence.

    This is the local backend: deterministic, dependency-free and good
    enough to prove the protocol, the budget, layered recall and the
    consolidation pass end to end.
    """

    def __init__(self) -> None:
        self._records: dict[str, MemoryRecord] = {}
        # (scope_project, scope_topic) -> record ids, for scoped search.
        self._scope_index: dict[tuple[str, str], set[str]] = {}
        # Diagnostics for the most recent search: how many records were
        # actually scored. Scoped search scores only its scope bucket.
        self.last_search_scanned: int = 0
        self.last_search_scope: tuple[Optional[str], Optional[str]] = (None, None)

    def add(self, record: MemoryRecord) -> MemoryRecord:
        existing = self._records.get(record.id)
        if existing is not None and existing is not record:
            # Never silently overwrite another record on an id collision.
            record.id = new_id("mem")
        self._records[record.id] = record
        self._scope_index.setdefault(record.scope, set()).add(record.id)
        return record

    def get(self, record_id: str) -> Optional[MemoryRecord]:
        return self._records.get(record_id)

    def get_evidence(self, pointer: str) -> Optional[str]:
        record = self._records.get(pointer)
        if record is None or not record.evidence:
            return None
        return record.evidence

    def list(
        self,
        kind: Optional[str] = None,
        scope_project: Optional[str] = None,
        scope_topic: Optional[str] = None,
        visibility: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[MemoryRecord]:
        records = list(self._records.values())
        if kind is not None:
            records = [r for r in records if r.kind == kind]
        if scope_project is not None:
            records = [r for r in records if r.scope_project == scope_project]
        if scope_topic is not None:
            records = [r for r in records if r.scope_topic == scope_topic]
        if visibility is not None:
            records = [r for r in records if r.visibility == visibility]
        if status is not None:
            records = [r for r in records if r.status == status]
        return sorted(records, key=lambda r: r.created_at)

    def _scope_candidates(
        self,
        scope_project: Optional[str],
        scope_topic: Optional[str],
    ) -> list[MemoryRecord]:
        """Records inside the requested scope, via the index (no full sweep)."""
        if scope_project is None and scope_topic is None:
            return list(self._records.values())
        ids: set[str] = set()
        for (project, topic), bucket in self._scope_index.items():
            if scope_project is not None and project != scope_project:
                continue
            if scope_topic is not None and topic != scope_topic:
                continue
            ids |= bucket
        return [self._records[i] for i in ids if i in self._records]

    def search(
        self,
        query: str,
        kinds: Iterable[str],
        limit: int = 10,
        scope_project: Optional[str] = None,
        scope_topic: Optional[str] = None,
        include_private: bool = False,
        include_untrusted: bool = False,
    ) -> list[tuple[MemoryRecord, float]]:
        terms = tokenize(query)
        kind_set = set(kinds)

        def eligible(record: MemoryRecord) -> bool:
            if include_private:
                return True
            if include_untrusted:
                return record.is_shared_verified
            return record.is_recallable()

        candidates = [
            record
            for record in self._scope_candidates(scope_project, scope_topic)
            if record.kind in kind_set and eligible(record)
        ]
        self.last_search_scanned = len(candidates)
        self.last_search_scope = (scope_project, scope_topic)
        scored = [(record, record.relevance(terms)) for record in candidates]
        scored = [(r, s) for r, s in scored if s > 0]
        scored.sort(
            key=lambda pair: (
                pair[1],
                pair[0].confidence or 0.0,
                pair[0].created_at,
            ),
            reverse=True,
        )
        return scored[:limit]

    def rebuild_index(self) -> dict[str, int]:
        """Rebuild the scope index from scratch; return bucket sizes.

        The consolidation pass calls this after promoting records, so the
        index it leaves behind is provably consistent with the records.
        """
        self._scope_index = {}
        for record in self._records.values():
            self._scope_index.setdefault(record.scope, set()).add(record.id)
        return {
            f"{project}/{topic}": len(ids)
            for (project, topic), ids in sorted(self._scope_index.items())
        }

    def shared_verified(self, kinds: Iterable[str] | None = None) -> list[MemoryRecord]:
        kind_set = set(kinds) if kinds is not None else None
        return [
            r
            for r in self.list()
            if r.is_shared_verified and (kind_set is None or r.kind in kind_set)
        ]

    # -- optional persistence -------------------------------------------------
    def save(self, path: str | Path) -> None:
        data = [
            {
                "id": r.id,
                "kind": r.kind,
                "agent_id": r.agent_id,
                "title": r.title,
                "summary": r.summary,
                "detail": r.detail,
                "resource": r.resource,
                "tags": list(r.tags),
                "metadata": r.metadata,
                "scope_project": r.scope_project,
                "scope_topic": r.scope_topic,
                "visibility": r.visibility,
                "verified": r.verified,
                "evidence": r.evidence,
                "source_ids": list(r.source_ids),
                "provenance": r.provenance,
                "confidence": r.confidence,
                "valid_from": r.valid_from,
                "valid_until": r.valid_until,
                "ttl_seconds": r.ttl_seconds,
                "status": r.status,
                "superseded_by": r.superseded_by,
                "status_reason": r.status_reason,
                "trust_history": r.trust_history,
                "created_at": r.created_at,
            }
            for r in self.list()
        ]
        Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "LocalMemoryStore":
        store = cls()
        items = json.loads(Path(path).read_text(encoding="utf-8"))
        ensure_id_counter_above(item.get("id", "") for item in items)
        for item in items:
            item["tags"] = tuple(item.get("tags", ()))
            item["source_ids"] = tuple(item.get("source_ids", ()))
            store.add(MemoryRecord(**item))
        return store
