"""Trust and governance for shared memory.

Shared memory without governance is just a faster shared mistake. Every
record carries provenance, a confidence score, a temporal validity window
and a lifecycle status (active / superseded / quarantined / expired).
Only active, in-window, sufficiently confident records may enter an
agent's context or be reused; everything else is preserved for audit and
explained, never silently injected.

The rules, deterministically and without any model:

- **Supersede, never overwrite.** When a newer solution or fact replaces
  an older one in the same scope and subject, the old record becomes
  ``superseded`` with a pointer to its replacement. It stays readable for
  audit and is never recalled again.
- **Expire loudly.** A record past its validity window (or TTL) leaves
  recall and is flagged for revalidation instead of being reused stale.
- **Quarantine conflicts.** Two active, contradictory memories for the
  same scope and subject are both quarantined -- out of automatic recall
  -- and a human decision request is recorded with both evidences side
  by side.
- **Quarantine poison.** Records from unverified sources, or below the
  confidence threshold, are never promoted to shared memory and never
  reused. Consolidation respects the same gate.
- **Human gate.** A human can approve (promote, raise confidence),
  reject (quarantine for good, lower confidence) and resolve a conflict
  (winner stays active, loser becomes superseded). Every decision is
  recorded with its provenance. Reuse feedback moves confidence too:
  successful reuse raises it, failed reuse lowers it and can quarantine.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .models import (
    ACTIVE,
    DECISION,
    DEFAULT_CONFIDENCE_THRESHOLD,
    EXPIRED,
    FACT,
    PROMOTABLE_KINDS,
    QUARANTINED,
    RAW_NOTE,
    SHARED,
    SUCCESS,
    SUPERSEDED,
    TRUST_REVIEW,
    MemoryRecord,
    normalize_key,
)
from .store import MemoryStore

# Kinds whose contradictions matter enough to quarantine automatically.
CONFLICT_KINDS = (SUCCESS, FACT, DECISION)

APPROVE_CONFIDENCE = 0.9
REUSE_SUCCESS_BONUS = 0.03
REUSE_FAILURE_PENALTY = 0.25


def source_is_trusted(record: MemoryRecord) -> bool:
    """False for explicitly unverified/external sources."""
    if record.metadata.get("source_verified") is False:
        return False
    provenance = (record.provenance or "").lower()
    return not provenance.startswith(("unverified", "external-unverified"))


def promotion_blockers(
    record: MemoryRecord,
    threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    now: float | None = None,
) -> list[str]:
    """Why a draft/record must not be promoted to shared memory."""
    blockers: list[str] = []
    if not record.verified:
        blockers.append("unverified draft")
    if not source_is_trusted(record):
        blockers.append(f"unverified source ({record.provenance})")
    if (record.confidence or 0.0) < threshold:
        blockers.append(
            f"confidence {record.confidence:.2f} below threshold "
            f"{threshold:.2f}"
        )
    if record.status in (QUARANTINED, SUPERSEDED, EXPIRED):
        blockers.append(f"status is {record.status}")
    now = time.time() if now is None else now
    if record.valid_until is not None and now > record.valid_until:
        blockers.append("validity window ended, needs revalidation")
    return blockers


@dataclass
class Conflict:
    """A quarantined contradiction awaiting a human decision."""

    scope_project: str
    scope_topic: str
    subject: str
    record_ids: list[str]
    review_id: str = ""

    def as_dict(self) -> dict:
        return {
            "scope_project": self.scope_project,
            "scope_topic": self.scope_topic,
            "subject": self.subject,
            "record_ids": list(self.record_ids),
            "review_id": self.review_id,
        }


@dataclass
class TrustReport:
    expired_ids: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    quarantined_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "expired_ids": list(self.expired_ids),
            "conflicts": [c.as_dict() for c in self.conflicts],
            "quarantined_ids": list(self.quarantined_ids),
        }


class TrustManager:
    """Governs the lifecycle of shared-memory records in a store."""

    def __init__(
        self,
        store: MemoryStore,
        threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.threshold = threshold
        self.clock = clock

    # -- helpers -------------------------------------------------------------
    def _record(self, record_id: str) -> MemoryRecord:
        record = self.store.get(record_id)
        if record is None:
            raise KeyError(f"unknown memory record {record_id}")
        return record

    def _log(self, record: MemoryRecord, action: str, actor: str,
             reason: str = "") -> None:
        record.trust_history.append(
            {
                "action": action,
                "actor": actor,
                "reason": reason,
                "at": self.clock(),
                "status": record.status,
                "confidence": record.confidence,
            }
        )

    def assess(self, record: MemoryRecord) -> list[str]:
        """Reasons the record is not recallable now (empty = trusted)."""
        return record.trust_reasons(now=self.clock(), threshold=self.threshold)

    # -- lifecycle -------------------------------------------------------------
    def supersede(
        self,
        old_id: str,
        new_id: str,
        reason: str = "",
        actor: str = "trust",
    ) -> MemoryRecord:
        """Mark ``old_id`` superseded by ``new_id``; preserved, never reused."""
        old = self._record(old_id)
        new = self._record(new_id)
        old.status = SUPERSEDED
        old.superseded_by = new.id
        old.status_reason = reason or f"replaced by {new.id}"
        now = self.clock()
        if old.valid_until is None or old.valid_until > now:
            old.valid_until = now
        self._log(old, "superseded", actor, old.status_reason)
        self._log(new, "supersedes", actor, f"replaces {old.id}: {reason}")
        return old

    def quarantine(
        self, record_id: str, reason: str, actor: str = "trust"
    ) -> MemoryRecord:
        record = self._record(record_id)
        record.status = QUARANTINED
        record.status_reason = reason
        self._log(record, "quarantined", actor, reason)
        return record

    def expire_due(self, now: float | None = None) -> list[MemoryRecord]:
        """Expire active records past their validity window."""
        now = self.clock() if now is None else now
        expired = []
        for record in self.store.list():
            if record.status != ACTIVE:
                continue
            if record.valid_until is not None and now > record.valid_until:
                record.status = EXPIRED
                record.status_reason = (
                    "validity window ended; flagged for revalidation"
                )
                self._log(record, "expired", "trust", record.status_reason)
                expired.append(record)
        return expired

    # -- conflicts -------------------------------------------------------------
    @staticmethod
    def _content_key(record: MemoryRecord) -> str:
        approach = str(record.metadata.get("approach", ""))
        return normalize_key(f"{approach} {record.summary}")

    def detect_conflicts(self) -> list[Conflict]:
        """Quarantine contradictory active memories; ask a human.

        Two active records contradict when they share kind, scope and
        subject but carry different content, and neither supersedes the
        other. Both leave automatic recall until a human picks a winner.
        """
        groups: dict[tuple, list[MemoryRecord]] = {}
        for record in self.store.list():
            if record.kind not in CONFLICT_KINDS:
                continue
            # Only recallable records can contradict each other: a
            # poisoned or expired record is already out of recall and
            # must not drag the correct record into quarantine with it.
            if not record.is_recallable(
                now=self.clock(), threshold=self.threshold
            ):
                continue
            key = (
                record.kind,
                record.scope_project,
                record.scope_topic,
                record.subject_key,
            )
            groups.setdefault(key, []).append(record)

        conflicts: list[Conflict] = []
        for (kind, project, topic, subject), group in sorted(groups.items()):
            if len(group) < 2:
                continue
            if len({self._content_key(r) for r in group}) < 2:
                continue  # same content recorded twice is not a conflict
            for record in group:
                self.quarantine(
                    record.id,
                    reason=(
                        f"conflicts with "
                        f"{[r.id for r in group if r.id != record.id]} "
                        f"on '{subject}' in {project}/{topic}; "
                        "awaiting human decision"
                    ),
                    actor="trust",
                )
            review = self.store.add(
                MemoryRecord(
                    kind=TRUST_REVIEW,
                    agent_id="trust",
                    title=f"Human decision needed: conflicting {kind} "
                          f"memories on '{subject}'",
                    summary=(
                        f"{len(group)} contradictory {kind} memories for "
                        f"{project}/{topic} subject '{subject}' were "
                        "quarantined. A human must choose the winner; "
                        "until then none of them is recalled or reused."
                    ),
                    detail="\n\n".join(
                        f"[{r.id}] confidence={r.confidence:.2f} "
                        f"provenance={r.provenance}\n"
                        f"Summary: {r.summary}\n"
                        f"Evidence (pointer {r.pointer}): "
                        f"{r.evidence or '(none recorded)'}"
                        for r in group
                    ),
                    scope_project=project,
                    scope_topic=topic,
                    provenance="trust:conflict-detection",
                    metadata={
                        "subject": subject,
                        "record_ids": [r.id for r in group],
                        "status": "awaiting-human",
                    },
                )
            )
            conflicts.append(
                Conflict(
                    scope_project=project,
                    scope_topic=topic,
                    subject=subject,
                    record_ids=[r.id for r in group],
                    review_id=review.id,
                )
            )
        return conflicts

    def pending_reviews(self) -> list[MemoryRecord]:
        return [
            r for r in self.store.list(TRUST_REVIEW)
            if r.metadata.get("status") == "awaiting-human"
        ]

    def _close_reviews_for(self, record_ids: set[str], actor: str,
                           outcome: str) -> None:
        for review in self.pending_reviews():
            if record_ids & set(review.metadata.get("record_ids", [])):
                review.metadata["status"] = "resolved"
                review.metadata["resolved_by"] = actor
                review.metadata["outcome"] = outcome

    # -- human gate -------------------------------------------------------------
    def approve(
        self, record_id: str, human: str, reason: str = ""
    ) -> MemoryRecord:
        """Human approval: promote to shared, activate, raise confidence."""
        record = self._record(record_id)
        if record.kind == RAW_NOTE:
            proposed = str(record.metadata.get("proposed_kind", "")).lower()
            if proposed in PROMOTABLE_KINDS:
                record.kind = proposed
            record.metadata["consolidation_status"] = "promoted-by-human"
        record.visibility = SHARED
        record.verified = True
        record.status = ACTIVE
        record.status_reason = ""
        record.superseded_by = ""
        record.confidence = max(record.confidence or 0.0, APPROVE_CONFIDENCE)
        record.provenance = f"{record.provenance}; approved by human:{human}"
        self._log(record, "approved", f"human:{human}", reason)
        self._close_reviews_for({record.id}, human, f"approved {record.id}")
        return record

    def reject(
        self, record_id: str, human: str, reason: str = ""
    ) -> MemoryRecord:
        """Human rejection: quarantine for good and lower confidence."""
        record = self._record(record_id)
        record.status = QUARANTINED
        record.status_reason = reason or "rejected by human"
        record.confidence = min(record.confidence or 0.0, 0.1)
        record.metadata["human_rejected"] = True
        self._log(record, "rejected", f"human:{human}", record.status_reason)
        self._close_reviews_for({record.id}, human, f"rejected {record.id}")
        return record

    def resolve_conflict(
        self,
        winner_id: str,
        human: str,
        reason: str = "",
        loser_ids: Optional[list[str]] = None,
    ) -> MemoryRecord:
        """Human picks the winner; losers become superseded by it."""
        winner = self._record(winner_id)
        if loser_ids is None:
            loser_ids = [
                r.id
                for r in self.store.list()
                if r.id != winner.id
                and r.kind == winner.kind
                and r.scope == winner.scope
                and r.subject_key == winner.subject_key
                and r.status == QUARANTINED
            ]
        self.approve(winner.id, human, reason or "chosen as conflict winner")
        for loser_id in loser_ids:
            self.supersede(
                loser_id,
                winner.id,
                reason=reason or f"human:{human} chose {winner.id}",
                actor=f"human:{human}",
            )
        self._close_reviews_for(
            {winner.id, *loser_ids}, human, f"winner {winner.id}"
        )
        return winner

    # -- reuse feedback -------------------------------------------------------------
    def record_reuse_feedback(
        self, record_id: str, success: bool, actor: str = "agent"
    ) -> MemoryRecord:
        """Successful reuse raises confidence; failed reuse lowers it and
        quarantines the record if it falls below the threshold."""
        record = self._record(record_id)
        if success:
            record.confidence = min(
                1.0, (record.confidence or 0.0) + REUSE_SUCCESS_BONUS
            )
            self._log(record, "reuse-succeeded", actor)
        else:
            record.confidence = max(
                0.0, (record.confidence or 0.0) - REUSE_FAILURE_PENALTY
            )
            self._log(record, "reuse-failed", actor)
            if record.confidence < self.threshold and record.status == ACTIVE:
                self.quarantine(
                    record.id,
                    reason=(
                        f"confidence fell to {record.confidence:.2f} after "
                        "failed reuse; awaiting human review"
                    ),
                    actor="trust",
                )
        return record

    # -- audit -----------------------------------------------------------------
    def ignored_related(self, record: MemoryRecord) -> list[dict]:
        """Same-scope, same-subject records that recall must ignore, and why."""
        ignored = []
        for other in self.store.list():
            if other.id == record.id:
                continue
            if other.scope != record.scope:
                continue
            if other.subject_key != record.subject_key:
                continue
            reasons = self.assess(other)
            if reasons:
                ignored.append(
                    {
                        "id": other.id,
                        "kind": other.kind,
                        "status": other.status,
                        "confidence": other.confidence,
                        "provenance": other.provenance,
                        "reasons": reasons,
                    }
                )
        return ignored

    def explain(self, record_id: str) -> dict:
        """Trust explanation for one record: used, ignored, and why."""
        record = self._record(record_id)
        return {
            "id": record.id,
            "kind": record.kind,
            "status": record.status,
            "confidence": record.confidence,
            "provenance": record.provenance,
            "valid_from": record.valid_from,
            "valid_until": record.valid_until,
            "superseded_by": record.superseded_by,
            "status_reason": record.status_reason,
            "recallable": record.is_recallable(
                now=self.clock(), threshold=self.threshold
            ),
            "blockers": self.assess(record),
            "evidence_pointer": record.pointer,
            "evidence_digest_verified": record.evidence_intact(),
            "ignored_related": self.ignored_related(record),
            "history": list(record.trust_history),
        }

    def run_governance(self) -> TrustReport:
        """One governance sweep: expire due records, quarantine conflicts."""
        expired = self.expire_due()
        conflicts = self.detect_conflicts()
        quarantined = [
            record_id for c in conflicts for record_id in c.record_ids
        ]
        return TrustReport(
            expired_ids=[r.id for r in expired],
            conflicts=conflicts,
            quarantined_ids=quarantined,
        )
