"""Core data model for Handoff.

Everything an agent learns is a structured record in shared memory. The
memory kinds that carry the product story are:

- ``success``  -- a solved problem, so nobody solves it twice.
- ``state``    -- a coordination note about work in progress, so nobody steps
  on anybody.
- ``failure``  -- a structured error record, so nobody fails the same way
  twice.
- ``fact``     -- a verified fact about a client/project or topic.
- ``decision`` -- a decision that was made, and why.

Supporting kinds (``decision_trace``, ``notice``, ``context_audit``) make
every decision auditable after the fact. ``raw_note`` records are private,
unverified drafts: they only become shared memory through the consolidation
pass (see ``handoff.consolidate``), and only when verified.

Every record carries a structured scope -- client/project plus topic -- so
search can filter by scope before scoring relevance instead of sweeping the
whole memory. Every record also separates three layers of text:

- ``summary``  -- the distilled version that may enter an agent's context.
- ``detail``   -- the full structured record behind the pointer.
- ``evidence`` -- the original verbatim source (ticket conversation, work
  trail), preserved intact and reachable through the pointer for audit.
  Consolidation never rewrites evidence; a SHA-256 digest recorded at
  creation lets the Auditor prove it is unchanged.
"""

from __future__ import annotations

import hashlib
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Any

SUCCESS = "success"
FAILURE = "failure"
STATE = "state"
FACT = "fact"
DECISION = "decision"
DECISION_TRACE = "decision_trace"
NOTICE = "notice"
CONTEXT_AUDIT = "context_audit"
RAW_NOTE = "raw_note"

# Kinds that consolidation can promote into shared memory.
PROMOTABLE_KINDS = (SUCCESS, FAILURE, FACT, DECISION)
# Kinds eligible for on-demand recall into an agent's context.
RECALL_KINDS = (SUCCESS, FAILURE, FACT, DECISION)
# Backwards-compatible alias from v0.
MEMORY_KINDS = (SUCCESS, FAILURE)

SHARED = "shared"
PRIVATE = "private"

# Trust/governance lifecycle (see handoff.trust). Shared memory without
# governance is just a faster shared mistake: only ``active`` records inside
# their validity window and above the confidence threshold may be recalled
# or reused. The rest stay preserved for audit, never injected.
ACTIVE = "active"
SUPERSEDED = "superseded"
QUARANTINED = "quarantined"
EXPIRED = "expired"
TRUST_STATUSES = (ACTIVE, SUPERSEDED, QUARANTINED, EXPIRED)
TRUST_REVIEW = "trust_review"
DEFAULT_CONFIDENCE_THRESHOLD = 0.5

_id_counter = itertools.count(1)


def new_id(prefix: str) -> str:
    return f"{prefix}-{next(_id_counter):04d}"


def ensure_id_counter_above(existing_ids) -> None:
    """Advance the id counter past any loaded ids (e.g. from a JSON store
    written by an earlier process), so new records never collide with
    loaded ones."""
    global _id_counter
    highest = 0
    for record_id in existing_ids:
        suffix = str(record_id).rsplit("-", 1)[-1]
        if suffix.isdigit():
            highest = max(highest, int(suffix))
    if highest:
        _id_counter = itertools.count(highest + 1)


def tokenize(text: str) -> set[str]:
    """Lowercase word tokens, used for relevance scoring."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def parse_scope(resource: str) -> tuple[str, str]:
    """Derive (client/project, topic) scope from a resource path.

    Resources look like ``tenant:northwind/auth/sso``: the client/project is
    ``northwind`` and the topic is ``auth``. Anything unparsable yields
    empty strings, which means "unscoped" (global).
    """
    if not resource:
        return "", ""
    head, _, rest = resource.partition("/")
    project = head.split(":", 1)[-1].strip()
    topic = rest.split("/", 1)[0].strip() if rest else ""
    return project, topic


def evidence_digest(evidence: str) -> str:
    return hashlib.sha256(evidence.encode("utf-8")).hexdigest()


def normalize_key(text: str) -> str:
    """Stable dedupe key: lowercase alphanumeric words, single-spaced."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


@dataclass
class Ticket:
    """A synthetic support ticket."""

    id: str
    title: str
    body: str
    resource: str  # the exact thing the work touches, e.g. "tenant:acme/auth/sso"
    requested_action: str
    proposed_approach: str = ""
    overwrites: bool = False  # True when the action replaces existing state

    @property
    def text(self) -> str:
        return f"{self.title} {self.body} {self.requested_action}"

    @property
    def scope_project(self) -> str:
        return parse_scope(self.resource)[0]

    @property
    def scope_topic(self) -> str:
        return parse_scope(self.resource)[1]


@dataclass
class MemoryRecord:
    """One structured record in shared memory.

    ``summary`` is the distilled version that may enter an agent's context
    under the context budget. ``detail`` is the full record and ``evidence``
    the verbatim original; both are reached through the pointer (this
    record's ``id``) only when an agent asks for them.

    Scope (``scope_project`` = client/project, ``scope_topic``) is derived
    from ``resource`` when not given explicitly. ``visibility`` is
    ``shared`` for team memory and ``private`` for an agent's unverified
    drafts; private or unverified records never enter another agent's
    context and are never returned by search unless explicitly requested.
    """

    kind: str
    agent_id: str
    title: str
    summary: str
    detail: str = ""
    resource: str = ""
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    scope_project: str = ""
    scope_topic: str = ""
    visibility: str = SHARED
    verified: bool = True
    evidence: str = ""
    source_ids: tuple[str, ...] = ()
    # Trust/governance metadata. ``provenance`` says who or what produced
    # the record (the verbatim evidence is behind the pointer);
    # ``confidence`` is a 0..1 score moved by human decisions and reuse
    # feedback; validity is a temporal window (``valid_from``/``valid_until``
    # epoch seconds, or ``ttl_seconds`` from creation); ``status`` is the
    # lifecycle above; ``superseded_by`` points at the replacement record.
    provenance: str = ""
    confidence: float | None = None
    valid_from: float | None = None
    valid_until: float | None = None
    ttl_seconds: float | None = None
    status: str = ACTIVE
    superseded_by: str = ""
    status_reason: str = ""
    trust_history: list[dict[str, Any]] = field(default_factory=list)
    id: str = field(default_factory=lambda: new_id("mem"))
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if not self.scope_project or not self.scope_topic:
            project, topic = parse_scope(self.resource)
            self.scope_project = self.scope_project or project
            self.scope_topic = self.scope_topic or topic
        if self.evidence and "evidence_sha256" not in self.metadata:
            self.metadata["evidence_sha256"] = evidence_digest(self.evidence)
        if not self.provenance:
            self.provenance = f"agent:{self.agent_id}"
        if self.confidence is None:
            # Verified shared memory starts trusted; anything unverified
            # starts below the recall threshold until a human or the
            # consolidation pass says otherwise.
            self.confidence = 0.85 if self.verified else 0.3
        self.confidence = max(0.0, min(1.0, float(self.confidence)))
        if self.valid_from is None:
            self.valid_from = self.created_at
        if self.valid_until is None and self.ttl_seconds is not None:
            self.valid_until = self.created_at + self.ttl_seconds

    @property
    def pointer(self) -> str:
        return self.id

    @property
    def scope(self) -> tuple[str, str]:
        return (self.scope_project, self.scope_topic)

    @property
    def is_shared_verified(self) -> bool:
        return self.visibility == SHARED and self.verified

    @property
    def subject_key(self) -> str:
        """Normalized subject identity within a scope (dedupe/conflicts)."""
        subject = (
            self.metadata.get("subject")
            or self.metadata.get("dedupe_key")
            or self.title
        )
        return normalize_key(str(subject))

    def trust_reasons(
        self,
        now: float | None = None,
        threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    ) -> list[str]:
        """Why this record must not be recalled/reused right now.

        Empty list means trusted: shared, verified, active, inside its
        validity window and at or above the confidence threshold.
        """
        now = time.time() if now is None else now
        reasons: list[str] = []
        if self.visibility != SHARED:
            reasons.append("private draft, not shared memory")
        if not self.verified:
            reasons.append("unverified")
        if self.status == SUPERSEDED:
            reasons.append(
                f"superseded by {self.superseded_by or 'a newer record'}"
                + (f" ({self.status_reason})" if self.status_reason else "")
            )
        elif self.status == QUARANTINED:
            reasons.append(
                "quarantined"
                + (f" ({self.status_reason})" if self.status_reason else "")
            )
        elif self.status == EXPIRED:
            reasons.append("expired, needs revalidation")
        elif self.status != ACTIVE:
            reasons.append(f"status is {self.status}")
        if self.valid_from is not None and now < self.valid_from:
            reasons.append("not yet valid")
        if self.valid_until is not None and now > self.valid_until:
            reasons.append("validity window ended, needs revalidation")
        if (self.confidence or 0.0) < threshold:
            reasons.append(
                f"confidence {self.confidence:.2f} below threshold "
                f"{threshold:.2f}"
            )
        return reasons

    def is_recallable(
        self,
        now: float | None = None,
        threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    ) -> bool:
        """True only when shared memory may enter context or be reused."""
        return not self.trust_reasons(now=now, threshold=threshold)

    @property
    def searchable_text(self) -> str:
        return " ".join(
            [self.title, self.summary, self.detail, self.resource, " ".join(self.tags)]
        )

    def relevance(self, query_terms: set[str]) -> float:
        """Fraction of query terms present in this record (0.0 to 1.0)."""
        if not query_terms:
            return 0.0
        hits = query_terms & tokenize(self.searchable_text)
        return len(hits) / len(query_terms)

    def fingerprint(self, kind: str | None = None) -> str:
        """Dedupe identity: kind + scope + normalized subject key."""
        subject = self.metadata.get("dedupe_key") or self.title
        return "|".join(
            [
                kind or self.kind,
                self.scope_project,
                self.scope_topic,
                normalize_key(str(subject)),
            ]
        )

    def evidence_intact(self) -> bool:
        """True when the verbatim evidence still matches its recorded digest."""
        recorded = self.metadata.get("evidence_sha256")
        if not self.evidence or not recorded:
            return False
        return evidence_digest(self.evidence) == recorded
