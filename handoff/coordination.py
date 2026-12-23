"""The symmetric coordination protocol.

Shared memory alone does not stop two agents from interfering with each
other. Coordination turns memory into governance. The same rules apply to
every agent, with no exceptions and no read-only privileged role:

1. Before executing anything, an agent reads the current state notes and the
   relevant failure records (the mandatory double pre-read).
2. If the work touches a resource another agent is already working on, the
   agent does not interfere. The blocked attempt is recorded and the
   executing agent is notified that someone is waiting.
3. Otherwise the agent writes a specific state note before starting: what it
   is doing, exactly which resource it is touching, and why. Writing the
   note alone is not enough; step 1 is what makes it work.
4. On completion the agent releases the note and notifies every waiter with
   a current-state report (what changed, what was released).
5. Each waiter then decides with that report in hand: proceed if the
   planned work no longer conflicts, or escalate to the human when the
   requested change would alter what was just changed.
6. Notes expire. A heartbeat keeps a live session's note alive; a dead
   session's note lapses instead of blocking the team forever.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .models import FAILURE, NOTICE, STATE, MemoryRecord, parse_scope
from .store import MemoryStore


def resources_overlap(a: str, b: str) -> bool:
    """True when two resource paths are the same or one contains the other."""
    if not a or not b:
        return False
    a_parts = [p for p in a.split("/") if p]
    b_parts = [p for p in b.split("/") if p]
    shorter = min(len(a_parts), len(b_parts))
    return a_parts[:shorter] == b_parts[:shorter]


@dataclass
class Intent:
    """What an agent wants to do, declared before it does it."""

    agent_id: str
    resource: str
    action: str  # what
    why: str  # why
    overwrites: bool = False


@dataclass
class PreflightResult:
    """Outcome of the mandatory double pre-read."""

    intent: Intent
    acquired: bool
    note: Optional[MemoryRecord] = None  # own state note when acquired
    blocked_by: Optional[MemoryRecord] = None  # conflicting note when blocked
    relevant_failures: list[tuple[MemoryRecord, float]] = field(default_factory=list)


@dataclass
class CompletionReport:
    agent_id: str
    resource: str
    summary: str
    changed_resources: tuple[str, ...] = ()


class CoordinationManager:
    """Owns state notes, blocked attempts, notices and lock expiry."""

    def __init__(
        self,
        store: MemoryStore,
        lock_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.lock_ttl = lock_ttl_seconds
        self.clock = clock

    # -- state notes ----------------------------------------------------------
    def active_notes(self) -> list[MemoryRecord]:
        self._expire_stale()
        return [
            note
            for note in self.store.list(STATE)
            if note.metadata.get("status") == "active"
        ]

    def _expire_stale(self) -> None:
        now = self.clock()
        for note in self.store.list(STATE):
            if note.metadata.get("status") != "active":
                continue
            if note.metadata.get("expires_at", 0) <= now:
                note.metadata["status"] = "expired"
                self._notify(
                    to_agent=note.agent_id,
                    title="State note expired",
                    summary=(
                        f"Note on {note.resource} expired without a heartbeat "
                        "and no longer blocks the team."
                    ),
                    resource=note.resource,
                )

    def _notify(self, to_agent: str, title: str, summary: str, resource: str) -> None:
        self.store.add(
            MemoryRecord(
                kind=NOTICE,
                agent_id="coordination",
                title=title,
                summary=summary,
                resource=resource,
                metadata={"to_agent": to_agent, "synthetic": True},
            )
        )

    def notices_for(self, agent_id: str) -> list[MemoryRecord]:
        return [
            n
            for n in self.store.list(NOTICE)
            if n.metadata.get("to_agent") == agent_id
        ]

    # -- the protocol ---------------------------------------------------------
    def preflight(self, intent: Intent, failure_query: str = "") -> PreflightResult:
        """Mandatory double pre-read, then acquire or block.

        Reads (a) active state notes and (b) relevant failure records before
        any execution. Every agent goes through this, every time.
        """
        project, _topic = parse_scope(intent.resource)
        failures = self.store.search(
            failure_query or f"{intent.action} {intent.resource}",
            kinds=[FAILURE],
            limit=5,
            # Failure pre-read stays inside the same client/project; topic
            # is left open because a dead end in one topic (cache) often
            # condemns the same approach in a neighbouring one.
            scope_project=project or None,
        )
        for note in self.active_notes():
            if note.agent_id == intent.agent_id:
                continue
            if resources_overlap(note.resource, intent.resource):
                # Blocked: record the attempt and warn the executing agent.
                waiters = note.metadata.setdefault("waiters", [])
                if intent.agent_id not in waiters:
                    waiters.append(intent.agent_id)
                self._notify(
                    to_agent=note.agent_id,
                    title="Blocked attempt on your resource",
                    summary=(
                        f"{intent.agent_id} tried to work on {intent.resource} "
                        f"({intent.action}) and is waiting for your completion "
                        "report instead of interfering."
                    ),
                    resource=intent.resource,
                )
                return PreflightResult(
                    intent=intent,
                    acquired=False,
                    blocked_by=note,
                    relevant_failures=failures,
                )

        now = self.clock()
        note = self.store.add(
            MemoryRecord(
                kind=STATE,
                agent_id=intent.agent_id,
                title=f"Working on {intent.resource}",
                summary=f"{intent.action} — {intent.why}",
                detail=(
                    f"Agent {intent.agent_id} is doing: {intent.action}. "
                    f"Exactly touching: {intent.resource}. Why: {intent.why}."
                ),
                resource=intent.resource,
                metadata={
                    "status": "active",
                    "action": intent.action,
                    "why": intent.why,
                    "heartbeat_at": now,
                    "expires_at": now + self.lock_ttl,
                    "waiters": [],
                    "synthetic": True,
                },
            )
        )
        return PreflightResult(
            intent=intent, acquired=True, note=note, relevant_failures=failures
        )

    def heartbeat(self, note_id: str) -> None:
        note = self.store.get(note_id)
        if note is None or note.metadata.get("status") != "active":
            return
        now = self.clock()
        note.metadata["heartbeat_at"] = now
        note.metadata["expires_at"] = now + self.lock_ttl

    def complete(self, note_id: str, report: CompletionReport) -> MemoryRecord:
        """Release a state note and notify waiters with the state report."""
        note = self.store.get(note_id)
        if note is None:
            raise KeyError(f"unknown state note {note_id}")
        note.metadata["status"] = "completed"
        note.metadata["report"] = report.summary
        note.metadata["changed_resources"] = list(report.changed_resources)
        for waiter in note.metadata.get("waiters", []):
            self._notify(
                to_agent=waiter,
                title="Work completed, current-state report",
                summary=(
                    f"{report.agent_id} finished on {report.resource}: "
                    f"{report.summary} Changed: "
                    f"{', '.join(report.changed_resources) or 'nothing'}. "
                    "Decide whether your planned work still applies."
                ),
                resource=report.resource,
            )
        return note

    @staticmethod
    def decide_after_completion(
        intent: Intent, report: CompletionReport
    ) -> tuple[str, str]:
        """A waiter's decision once the completion report arrives.

        Returns ("proceed", reason) or ("escalate", reason). Escalation is
        for the case where executing as planned would alter what the other
        agent just changed; that choice belongs to the human.
        """
        touched = [
            r for r in report.changed_resources if resources_overlap(r, intent.resource)
        ]
        if touched and intent.overwrites:
            return (
                "escalate",
                f"Planned work would overwrite {', '.join(touched)}, which "
                f"{report.agent_id} just changed. Asking the human to decide.",
            )
        return (
            "proceed",
            "Completion report shows no conflict with the planned work.",
        )
