"""The consolidation pass: raw drafts in, clean shared memory out.

During the day agents leave private ``raw_note`` drafts behind: candidate
solutions, failures, facts and decisions mined from ticket conversations.
A draft is not team truth. The consolidation pass -- run manually or on a
schedule, e.g. nightly from cron -- turns drafts into governed shared
memory:

1. **Mine** recent private raw notes that have not been consolidated yet.
2. **Extract** each note's kind (success / failure / fact / decision),
   deterministically: an explicit ``proposed_kind`` wins, otherwise simple
   keyword rules classify the note. No LLM is involved in this version,
   and the report says so.
3. **Deduplicate** notes that say the same thing in the same scope (same
   kind + client/project + topic + normalized subject). Duplicates are
   merged, never deleted: their verbatim evidence stays reachable.
4. **Promote only the verified.** A group becomes shared memory only if at
   least one note in it is verified (checks passed, human confirmed).
   Unverified drafts are held back, with the reason recorded; they never
   enter another agent's context.
5. **Refresh summaries and the scope index**, so the next scoped search
   sees the cleaned memory.

Evidence is never rewritten: a promoted record carries the primary
verified note's verbatim evidence, and every source note keeps its own.
Running the pass twice is idempotent -- the second run promotes nothing
new.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field

from .models import (
    DECISION,
    FACT,
    FAILURE,
    PRIVATE,
    PROMOTABLE_KINDS,
    RAW_NOTE,
    SHARED,
    SUCCESS,
    MemoryRecord,
    normalize_key,
)
from .store import LocalMemoryStore, MemoryStore
from .trust import TrustManager, promotion_blockers

# Deterministic extraction rules, checked in order. Honest labelling: this
# is keyword classification, not model extraction.
_EXTRACTION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (FAILURE, ("failed", "failure", "error", "broke", "dead end", "avoid")),
    (DECISION, ("decided", "decision", "agreed", "approved", "chose")),
    (FACT, ("fact:", "plan is", "contract", "limit is", "runs on")),
    (SUCCESS, ("solved", "fixed", "resolved", "restored", "works now")),
)


def extract_kind(note: MemoryRecord) -> str:
    """Deterministic kind extraction for a raw note."""
    proposed = str(note.metadata.get("proposed_kind", "")).lower()
    if proposed in PROMOTABLE_KINDS:
        return proposed
    text = f"{note.title} {note.summary}".lower()
    for kind, keywords in _EXTRACTION_RULES:
        if any(word in text for word in keywords):
            return kind
    return FACT


def raw_note(
    *,
    agent_id: str,
    title: str,
    summary: str,
    resource: str,
    evidence: str,
    proposed_kind: str = "",
    verified: bool = False,
    dedupe_key: str = "",
    detail: str = "",
    metadata: dict | None = None,
    confidence: float | None = None,
    provenance: str = "",
    valid_until: float | None = None,
    ttl_seconds: float | None = None,
    source_verified: bool | None = None,
) -> MemoryRecord:
    """Build a private draft note, as an agent would leave after a ticket."""
    meta = dict(metadata or {})
    if proposed_kind:
        meta["proposed_kind"] = proposed_kind
    if dedupe_key:
        meta["dedupe_key"] = dedupe_key
    if source_verified is not None:
        meta["source_verified"] = source_verified
    return MemoryRecord(
        kind=RAW_NOTE,
        agent_id=agent_id,
        title=title,
        summary=summary,
        detail=detail,
        resource=resource,
        metadata=meta,
        visibility=PRIVATE,
        verified=verified,
        evidence=evidence,
        confidence=confidence,
        provenance=provenance,
        valid_until=valid_until,
        ttl_seconds=ttl_seconds,
    )


@dataclass
class ConsolidationReport:
    scanned: int = 0
    groups: int = 0
    promoted: int = 0
    merged_into_existing: int = 0
    duplicates_merged: int = 0
    held_unverified: int = 0
    held_quarantined: int = 0
    conflicts_detected: int = 0
    expired: int = 0
    summaries_refreshed: int = 0
    promoted_ids: list[str] = field(default_factory=list)
    held_ids: list[str] = field(default_factory=list)
    quarantined_ids: list[str] = field(default_factory=list)
    duplicate_ids: list[str] = field(default_factory=list)
    index_buckets: dict[str, int] = field(default_factory=dict)
    extraction: str = "deterministic rules (no LLM)"

    def as_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "groups": self.groups,
            "promoted": self.promoted,
            "merged_into_existing": self.merged_into_existing,
            "duplicates_merged": self.duplicates_merged,
            "held_unverified": self.held_unverified,
            "held_quarantined": self.held_quarantined,
            "conflicts_detected": self.conflicts_detected,
            "expired": self.expired,
            "summaries_refreshed": self.summaries_refreshed,
            "promoted_ids": self.promoted_ids,
            "held_ids": self.held_ids,
            "quarantined_ids": self.quarantined_ids,
            "duplicate_ids": self.duplicate_ids,
            "index_buckets": self.index_buckets,
            "extraction": self.extraction,
        }


class Consolidator:
    """Mines private drafts and promotes the verified ones to shared memory."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def _pending_notes(self) -> list[MemoryRecord]:
        return [
            note
            for note in self.store.list(RAW_NOTE, visibility=PRIVATE)
            if not note.metadata.get("consolidated_into")
            and note.metadata.get("consolidation_status")
            not in ("held", "quarantined")
        ]

    def _existing_shared(self) -> dict[str, MemoryRecord]:
        existing: dict[str, MemoryRecord] = {}
        for record in self.store.list():
            if record.is_recallable() and record.kind in PROMOTABLE_KINDS:
                existing.setdefault(record.fingerprint(), record)
        return existing

    def run(self) -> ConsolidationReport:
        report = ConsolidationReport()
        notes = self._pending_notes()
        report.scanned = len(notes)

        # Group by dedupe identity: extracted kind + scope + subject.
        groups: dict[str, list[MemoryRecord]] = {}
        for note in notes:
            kind = extract_kind(note)
            note.metadata["extracted_kind"] = kind
            groups.setdefault(note.fingerprint(kind), []).append(note)
        report.groups = len(groups)

        existing = self._existing_shared()

        for fingerprint, group in sorted(groups.items()):
            group.sort(key=lambda n: n.created_at)
            verified_notes = [
                n for n in group if n.verified and not promotion_blockers(n)
            ]
            poisoned_notes = [
                n for n in group
                if n.verified and promotion_blockers(n)
            ]
            if poisoned_notes and not verified_notes:
                # Verified on paper, poisoned in provenance/confidence:
                # quarantine, never promote, never reuse.
                for note in group:
                    blockers = promotion_blockers(note) or ["unverified draft"]
                    note.status = "quarantined"
                    note.status_reason = "; ".join(blockers)
                    note.metadata["consolidation_status"] = "quarantined"
                    note.metadata["held_reason"] = note.status_reason
                    report.quarantined_ids.append(note.id)
                report.held_quarantined += len(group)
                continue
            if not verified_notes:
                # A draft nobody verified never becomes team truth.
                for note in group:
                    note.metadata["consolidation_status"] = "held"
                    note.metadata["held_reason"] = "unverified draft"
                    report.held_ids.append(note.id)
                report.held_unverified += len(group)
                continue

            primary = verified_notes[0]
            kind = extract_kind(primary)
            source_ids = tuple(n.id for n in group)
            duplicates = [n for n in group if n.id != primary.id]

            target = existing.get(fingerprint)
            if target is not None:
                # Already known: merge provenance, refresh the summary,
                # do not create a second copy of the same memory.
                merged_sources = tuple(
                    dict.fromkeys(target.source_ids + source_ids)
                )
                target.source_ids = merged_sources
                target.metadata["merged_from"] = list(merged_sources)
                if primary.summary and primary.summary != target.summary:
                    target.summary = primary.summary
                    report.summaries_refreshed += 1
                report.merged_into_existing += 1
            else:
                target = self.store.add(
                    MemoryRecord(
                        kind=kind,
                        agent_id="consolidation",
                        title=primary.title,
                        summary=primary.summary,
                        detail=primary.detail
                        or (
                            f"Consolidated from {len(group)} raw note(s) "
                            f"in scope {primary.scope_project}/"
                            f"{primary.scope_topic}; verified source "
                            f"{primary.id}."
                        ),
                        resource=primary.resource,
                        tags=primary.tags,
                        scope_project=primary.scope_project,
                        scope_topic=primary.scope_topic,
                        visibility=SHARED,
                        verified=True,
                        provenance=(
                            f"{primary.provenance}; "
                            f"consolidated from {primary.id}"
                        ),
                        confidence=primary.confidence,
                        valid_from=primary.valid_from,
                        valid_until=primary.valid_until,
                        # Verbatim evidence of the verified source,
                        # carried over untouched.
                        evidence=primary.evidence,
                        source_ids=source_ids,
                        metadata={
                            **{
                                k: v
                                for k, v in primary.metadata.items()
                                if k
                                not in (
                                    "proposed_kind",
                                    "extracted_kind",
                                    "consolidation_status",
                                )
                            },
                            "consolidated_from": list(source_ids),
                            "verified_source": primary.id,
                        },
                    )
                )
                existing[fingerprint] = target
                report.promoted += 1
                report.promoted_ids.append(target.id)
                report.summaries_refreshed += 1

            for note in group:
                note.metadata["consolidated_into"] = target.id
                note.metadata["consolidation_status"] = (
                    "promoted" if note.id == primary.id else "duplicate-merged"
                )
            report.duplicates_merged += len(duplicates)
            report.duplicate_ids.extend(n.id for n in duplicates)

        governance = TrustManager(self.store).run_governance()
        report.expired = len(governance.expired_ids)
        report.conflicts_detected = len(governance.conflicts)
        report.quarantined_ids.extend(governance.quarantined_ids)

        rebuild = getattr(self.store, "rebuild_index", None)
        if rebuild is not None:
            report.index_buckets = rebuild()
        return report


def seed_raw_demo(store: LocalMemoryStore) -> list[MemoryRecord]:
    """Synthetic raw drafts for the demo and the CLI: duplicates, an
    unverified guess, a failure, a fact, a decision, and another client's
    note on the same topic (which must stay in its own scope)."""
    notes = [
        raw_note(
            agent_id="resolver-1",
            title="SSO loop fixed by certificate update",
            summary=(
                "SSO redirect loop for northwind/auth was fixed by updating "
                "the SAML signing certificate and clearing the metadata cache."
            ),
            resource="tenant:northwind/auth/sso",
            evidence=(
                "Customer: login loops since this morning.\n"
                "Agent: IdP rotated its signing certificate; updated SAML "
                "certificate, cleared metadata cache.\n"
                "Customer: login works now, thanks."
            ),
            proposed_kind=SUCCESS,
            verified=True,
            dedupe_key="sso loop certificate fix",
        ),
        raw_note(
            agent_id="resolver-2",
            title="SSO loop fixed by certificate update (again)",
            summary=(
                "Same SSO redirect loop, same fix: update the SAML signing "
                "certificate and clear the metadata cache."
            ),
            resource="tenant:northwind/auth/sso",
            evidence=(
                "Customer: SSO keeps looping to the login page.\n"
                "Agent: applied the known certificate fix; verified login."
            ),
            proposed_kind=SUCCESS,
            verified=True,
            dedupe_key="sso loop certificate fix",
        ),
        raw_note(
            agent_id="triage-1",
            title="Maybe the SSO loop is a DNS problem",
            summary="Unverified guess: SSO loop might be DNS. Nobody checked.",
            resource="tenant:northwind/auth/sso",
            evidence="Agent note: hunch only, no checks run.",
            proposed_kind=SUCCESS,
            verified=False,
            dedupe_key="sso loop dns guess",
        ),
        raw_note(
            agent_id="resolver-1",
            title="Flushing all sessions failed",
            summary=(
                "Approach 'flush-all-sessions' failed for northwind/cache; "
                "use a targeted cache clear instead."
            ),
            resource="tenant:northwind/cache/session-store",
            evidence=(
                "Agent: flushed all sessions; users were logged out and "
                "the stale data remained. Rolled back."
            ),
            proposed_kind=FAILURE,
            verified=True,
            dedupe_key="flush all sessions failure",
            metadata={
                "failed_approach": "flush-all-sessions",
                "correct_path": "targeted-fix",
            },
        ),
        raw_note(
            agent_id="resolver-2",
            title="Northwind auth fact",
            summary=(
                "Fact: northwind/auth uses SAML with certificates rotated "
                "every 90 days."
            ),
            resource="tenant:northwind/auth/sso",
            evidence="Customer admin: we rotate the IdP certificate every 90 days.",
            proposed_kind=FACT,
            verified=True,
            dedupe_key="northwind saml rotation fact",
            metadata={"critical": True},
        ),
        raw_note(
            agent_id="auditor-1",
            title="Decision: certificate runbook",
            summary=(
                "Decided: northwind/auth certificate rotation gets a "
                "runbook and a calendar reminder 7 days ahead."
            ),
            resource="tenant:northwind/auth/sso",
            evidence="Team decision recorded after the second SSO loop incident.",
            proposed_kind=DECISION,
            verified=True,
            dedupe_key="certificate runbook decision",
        ),
        raw_note(
            agent_id="resolver-1",
            title="SSO loop fixed by certificate update (globex)",
            summary=(
                "SSO redirect loop for globex/auth was fixed by updating "
                "the SAML signing certificate."
            ),
            resource="tenant:globex/auth/sso",
            evidence=(
                "Customer (globex): SSO loop after certificate change.\n"
                "Agent: updated certificate; login verified."
            ),
            proposed_kind=SUCCESS,
            verified=True,
            dedupe_key="sso loop certificate fix",
        ),
    ]
    for note in notes:
        store.add(note)
    return notes


def main(argv: list[str] | None = None) -> int:
    """CLI: run one consolidation pass.

    With no arguments it runs on the synthetic demo drafts so the pass can
    be inspected safely. With ``--input``/``--output`` it consolidates a
    local JSON store file, which is how a scheduler (cron) would run it:

        0 3 * * *  cd /path/to/handoff && python3 -m handoff.consolidate \\
            --input memory.json --output memory.json
    """
    parser = argparse.ArgumentParser(description="Handoff consolidation pass")
    parser.add_argument("--input", help="local JSON store to consolidate")
    parser.add_argument("--output", help="where to write the consolidated store")
    parser.add_argument("--json", action="store_true", help="print report as JSON")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.input:
        store = LocalMemoryStore.load(args.input)
    else:
        store = LocalMemoryStore()
        seed_raw_demo(store)

    before_shared = len(
        [r for r in store.list() if r.is_shared_verified and r.kind in PROMOTABLE_KINDS]
    )
    report = Consolidator(store).run()
    after_shared = len(
        [r for r in store.list() if r.is_shared_verified and r.kind in PROMOTABLE_KINDS]
    )

    if args.output:
        store.save(args.output)

    if args.json:
        print(
            json.dumps(
                {
                    "shared_before": before_shared,
                    "shared_after": after_shared,
                    **report.as_dict(),
                },
                indent=2,
            )
        )
    else:
        print("Handoff consolidation pass (deterministic rules, no LLM)")
        print(f"  raw drafts scanned:      {report.scanned}")
        print(f"  groups after dedupe:     {report.groups}")
        print(f"  promoted to shared:      {report.promoted}")
        print(f"  merged into existing:    {report.merged_into_existing}")
        print(f"  duplicates merged:       {report.duplicates_merged}")
        print(f"  held back (unverified):  {report.held_unverified}")
        print(f"  quarantined (untrusted): {report.held_quarantined}")
        print(f"  conflicts quarantined:   {report.conflicts_detected}")
        print(f"  expired:                 {report.expired}")
        print(f"  shared memory:           {before_shared} -> {after_shared}")
        print(f"  scope index buckets:     {len(report.index_buckets)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
