"""The three Handoff agents: Triage, Resolver and Auditor.

The "model" in this version is a deterministic, rule-based stand-in so the demo and
tests are reproducible without API keys. Simulated model calls are counted
explicitly and labelled simulated wherever they are reported. Swapping in a
real LLM changes the solver, not the memory, coordination or budget layers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .context import ContextBudget, ContextPackage
from .coordination import CompletionReport, CoordinationManager, Intent, PreflightResult
from .models import DECISION_TRACE, FAILURE, SUCCESS, MemoryRecord, Ticket
from .store import MemoryStore
from .trust import TrustManager

REUSE_THRESHOLD = 0.25

CATEGORY_KEYWORDS = {
    "authentication": ("sso", "login", "saml", "password", "certificate", "session"),
    "billing": ("invoice", "billing", "payment", "refund", "charge"),
    "performance": ("slow", "timeout", "cache", "latency", "queue"),
    "access": ("permission", "role", "access", "invite", "seat"),
}


@dataclass
class AgentResult:
    agent_id: str
    status: str  # solved | reused | blocked | escalated | explained | classified
    answer: str
    citations: list[str] = field(default_factory=list)
    simulated_model_calls: int = 0
    real_model_calls: int = 0
    model_usage: dict = field(default_factory=dict)
    context: Optional[ContextPackage] = None
    avoided_failure_id: Optional[str] = None
    record_id: Optional[str] = None


class Agent:
    """Base class: every agent follows the same protocol, no exceptions."""

    role = "agent"

    def __init__(
        self,
        agent_id: str,
        store: MemoryStore,
        coordinator: CoordinationManager,
        budget: ContextBudget,
    ) -> None:
        self.agent_id = agent_id
        self.store = store
        self.coordinator = coordinator
        self.budget = budget
        self.trust = TrustManager(store)

    def _state_summary(self) -> str:
        notes = self.coordinator.active_notes()
        if not notes:
            return "Current state: no work in progress."
        lines = ["Current state, work in progress:"]
        for note in notes:
            lines.append(f"- {note.agent_id} on {note.resource}: {note.summary}")
        return "\n".join(lines)

    def context_for(self, ticket: Ticket) -> ContextPackage:
        return self.budget.build(
            role=self.role,
            query=ticket.text,
            state_summary=self._state_summary(),
            ticket_text=f"Ticket {ticket.id}: {ticket.title}. {ticket.body}",
            scope_project=ticket.scope_project,
            scope_topic=ticket.scope_topic,
        )

    def preflight(self, ticket: Ticket, action: str) -> PreflightResult:
        intent = Intent(
            agent_id=self.agent_id,
            resource=ticket.resource,
            action=action,
            why=f"ticket {ticket.id}: {ticket.title}",
            overwrites=ticket.overwrites,
        )
        return self.coordinator.preflight(
            intent, failure_query=f"{ticket.text} {ticket.proposed_approach}"
        )

    def find_reusable_solution(
        self, ticket: Ticket
    ) -> Optional[tuple[MemoryRecord, float]]:
        """Reuse only on a strong match: relevance plus title overlap.

        A weak keyword resemblance must not turn an unrelated historical
        record into an answer. The title-overlap gate keeps reuse honest.
        """
        from .models import tokenize

        title_terms = tokenize(ticket.title)
        # Scoped search: a solution recorded for another client or topic is
        # never even scored, so it can never be reused here by accident.
        for record, score in self.store.search(
            ticket.text,
            kinds=[SUCCESS],
            limit=5,
            scope_project=ticket.scope_project or None,
            scope_topic=ticket.scope_topic or None,
        ):
            if score < REUSE_THRESHOLD:
                continue
            overlap = len(title_terms & tokenize(record.title)) / max(
                1, len(title_terms)
            )
            if overlap > 0.5:
                return record, score
        return None

    def find_blocking_failure(
        self, ticket: Ticket
    ) -> Optional[MemoryRecord]:
        """A failure record that condemns the ticket's proposed approach."""
        if not ticket.proposed_approach:
            return None
        for record in self.store.list(FAILURE):
            if not record.is_recallable():
                continue  # superseded/quarantined/expired failures do not govern
            if record.scope_project not in ("", ticket.scope_project):
                continue  # another client's failure does not govern here
            if record.metadata.get("failed_approach") == ticket.proposed_approach:
                return record
        return None


class TriageAgent(Agent):
    role = "triage"

    def handle(self, ticket: Ticket) -> AgentResult:
        context = self.context_for(ticket)
        category = self.classify(ticket)
        reusable = self.find_reusable_solution(ticket)
        if reusable:
            record, score = reusable
            self.trust.record_reuse_feedback(record.id, True, self.agent_id)
            return AgentResult(
                agent_id=self.agent_id,
                status="reused",
                answer=(
                    f"[{category}] Known problem. Reusing prior solution: "
                    f"{record.summary}"
                ),
                citations=[record.id],
                simulated_model_calls=0,
                context=context,
                record_id=record.id,
            )
        return AgentResult(
            agent_id=self.agent_id,
            status="classified",
            answer=f"[{category}] No prior solution in shared memory. Routing to Resolver.",
            simulated_model_calls=1,
            context=context,
        )

    @staticmethod
    def classify(ticket: Ticket) -> str:
        text = ticket.text.lower()
        for category, keywords in CATEGORY_KEYWORDS.items():
            if any(word in text for word in keywords):
                return category
        return "general"


class ResolverAgent(Agent):
    role = "resolver"

    def __init__(self, *args, solver=None, **kwargs) -> None:
        """``solver`` optionally injects a real LLM (see handoff.llm).

        Without it, behaviour is exactly the published deterministic
        prototype. With it, only genuinely new tickets cost a real call;
        reuse from success memory still costs zero.
        """
        super().__init__(*args, **kwargs)
        self.solver = solver

    def solve(
        self,
        ticket: Ticket,
        failing_approaches: frozenset[str] = frozenset(),
    ) -> AgentResult:
        """Solve a ticket under the full protocol.

        ``failing_approaches`` simulates approaches that fail in the real
        environment; the first failure is recorded so the next agent avoids
        it. That is the failure-learning loop, exercised by the demo.
        """
        context = self.context_for(ticket)

        reusable = self.find_reusable_solution(ticket)
        if reusable:
            record, score = reusable
            self.trust.record_reuse_feedback(record.id, True, self.agent_id)
            return AgentResult(
                agent_id=self.agent_id,
                status="reused",
                answer=f"Answered from success memory: {record.summary}",
                citations=[record.id],
                simulated_model_calls=0,
                context=context,
                record_id=record.id,
            )

        preflight = self.preflight(ticket, action=ticket.requested_action)
        if not preflight.acquired:
            blocker = preflight.blocked_by
            return AgentResult(
                agent_id=self.agent_id,
                status="blocked",
                answer=(
                    f"Not interfering: {blocker.agent_id} is working on "
                    f"{blocker.resource} ({blocker.summary}). Waiting for "
                    "their completion report."
                ),
                citations=[blocker.id],
                simulated_model_calls=0,
                context=context,
            )

        calls = 0
        approach = ticket.proposed_approach or "standard-diagnosis"
        avoided_failure_id: Optional[str] = None

        blocking_failure = self.find_blocking_failure(ticket)
        if blocking_failure is not None:
            # Failure memory protects this agent from a known dead end.
            avoided_failure_id = blocking_failure.id
            approach = blocking_failure.metadata.get(
                "correct_path", "standard-diagnosis"
            )
        elif approach in failing_approaches:
            calls += 1  # simulated attempt that fails
            failure = self.store.add(
                MemoryRecord(
                    kind=FAILURE,
                    agent_id=self.agent_id,
                    title=f"Failed approach for {ticket.title}",
                    summary=(
                        f"Approach '{approach}' failed on {ticket.resource}; "
                        "use targeted fix instead."
                    ),
                    detail=(
                        f"Tried: {approach}. Context: ticket {ticket.id}, "
                        f"{ticket.body} Cause: the approach does not address "
                        "the root cause and risks wider impact. Correct path: "
                        "targeted-fix."
                    ),
                    resource=ticket.resource,
                    tags=tuple(ticket.title.lower().split()),
                    evidence=(
                        f"Ticket {ticket.id} conversation (synthetic, verbatim):\n"
                        f"Customer: {ticket.body}\n"
                        f"Agent: tried '{approach}'; it failed and was rolled back."
                    ),
                    metadata={
                        "failed_approach": approach,
                        "correct_path": "targeted-fix",
                        "ticket_id": ticket.id,
                        "synthetic": True,
                    },
                )
            )
            avoided_failure_id = failure.id
            approach = "targeted-fix"

        model_usage: dict = {}
        real_calls = 0
        if self.solver is not None:
            try:
                solution, model_usage = self.solver(ticket, approach, context)
            except Exception:
                # Never leave a coordination note held by a failed call:
                # report completion (with the failure) so waiters can decide.
                self.coordinator.complete(
                    preflight.note.id,
                    CompletionReport(
                        agent_id=self.agent_id,
                        resource=ticket.resource,
                        summary=f"Ticket {ticket.id} solver call failed; nothing changed.",
                        changed_resources=(),
                    ),
                )
                raise
            real_calls = 1
        else:
            calls += 2  # simulated plan + verify
            solution = self._solution_text(ticket, approach)
        success = self.store.add(
            MemoryRecord(
                kind=SUCCESS,
                agent_id=self.agent_id,
                title=f"Solved: {ticket.title}",
                summary=solution,
                detail=(
                    f"Ticket {ticket.id}: {ticket.body} "
                    f"Requested: {ticket.requested_action}. "
                    f"Approach used: {approach}. "
                    + (
                        f"Solved by real LLM ({model_usage.get('model', 'unknown')}); "
                        f"API-reported usage: {model_usage}. "
                        if real_calls
                        else "Evidence: synthetic checks passed after the fix; "
                    )
                    + "no customer data involved."
                ),
                resource=ticket.resource,
                tags=tuple(ticket.title.lower().split()),
                evidence=(
                    f"Ticket {ticket.id} conversation (synthetic, verbatim):\n"
                    f"Customer: {ticket.body}\n"
                    f"Requested: {ticket.requested_action}.\n"
                    f"Agent: applied '{approach}'; synthetic checks passed.\n"
                    "Customer: confirmed resolved."
                ),
                metadata={
                    "ticket_id": ticket.id,
                    "approach": approach,
                    "dedupe_key": ticket.title,
                    "solver": "real_llm" if real_calls else "deterministic",
                    "model_usage": model_usage,
                    "synthetic": True,
                },
            )
        )
        self.store.add(
            MemoryRecord(
                kind=DECISION_TRACE,
                agent_id=self.agent_id,
                title=f"Decision trace for ticket {ticket.id}",
                summary=(
                    f"Chose '{approach}' after the double pre-read "
                    f"(state notes + failure records). Context budget: "
                    f"{context.total_tokens} tokens."
                ),
                detail=(
                    f"Pre-read failures considered: "
                    f"{[r.id for r, _ in preflight.relevant_failures]}. "
                    f"Avoided failure: {avoided_failure_id}. "
                    f"Simulated model calls: {calls}. "
                    f"Real model calls: {real_calls}."
                ),
                resource=ticket.resource,
                metadata={
                    "ticket_id": ticket.id,
                    "success_record_id": success.id,
                    "approach": approach,
                    "avoided_failure_id": avoided_failure_id,
                    "context_tokens": context.total_tokens,
                    "simulated_model_calls": calls,
                    "real_model_calls": real_calls,
                    "model_usage": model_usage,
                    "synthetic": True,
                },
            )
        )
        self.coordinator.complete(
            preflight.note.id,
            CompletionReport(
                agent_id=self.agent_id,
                resource=ticket.resource,
                summary=f"Ticket {ticket.id} solved with '{approach}'.",
                changed_resources=(ticket.resource,),
            ),
        )
        return AgentResult(
            agent_id=self.agent_id,
            status="solved",
            answer=solution,
            citations=[success.id],
            simulated_model_calls=calls,
            real_model_calls=real_calls,
            model_usage=model_usage,
            context=context,
            avoided_failure_id=avoided_failure_id,
            record_id=success.id,
        )

    @staticmethod
    def _solution_text(ticket: Ticket, approach: str) -> str:
        return (
            f"Resolved '{ticket.title}' on {ticket.resource} using "
            f"'{approach}': applied the targeted change, verified with "
            "synthetic checks, and recorded the fix for reuse."
        )


class AuditorAgent(Agent):
    role = "auditor"

    def explain(self, success_record_id: str) -> AgentResult:
        """Explain a past decision from shared memory alone.

        The Auditor starts as a fresh session with no local history; if the
        shared memory cannot answer, it says what is missing.
        """
        record = self.store.get(success_record_id)
        if record is None:
            return AgentResult(
                agent_id=self.agent_id,
                status="explained",
                answer=f"No record {success_record_id} in shared memory. Cannot explain.",
                simulated_model_calls=0,
            )
        traces = [
            t
            for t in self.store.list(DECISION_TRACE)
            if t.metadata.get("success_record_id") == success_record_id
        ]
        gaps = []
        if not traces:
            gaps.append("no decision trace recorded")
        if not record.detail:
            gaps.append("no detailed evidence recorded")
        # Summary + pointer: follow the pointer to the verbatim original
        # and prove it is intact before trusting the summary.
        evidence = self.store.get_evidence(record.pointer)
        if not evidence:
            gaps.append("no verbatim evidence behind the pointer")
        elif not record.evidence_intact():
            gaps.append("evidence digest mismatch: original was altered")

        trust = self.trust.explain(record.id)
        if not trust["recallable"]:
            gaps.append(
                "memory is not recallable: " + "; ".join(trust["blockers"])
            )
        lines = [
            f"Decision: {record.summary}",
            f"Made by {record.agent_id} on {record.resource}.",
            f"Trust: status={trust['status']}, "
            f"confidence={trust['confidence']:.2f}, "
            f"provenance={trust['provenance']}, "
            f"valid_until={trust['valid_until']}, "
            f"recallable={trust['recallable']}.",
        ]
        for ignored in trust["ignored_related"]:
            lines.append(
                f"Ignored related memory {ignored['id']} "
                f"({ignored['status']}, confidence="
                f"{ignored['confidence']:.2f}, "
                f"provenance={ignored['provenance']}): "
                + "; ".join(ignored["reasons"])
                + "."
            )
        for trace in traces:
            lines.append(f"Why: {trace.summary} {trace.detail}")
        if evidence:
            lines.append(
                f"Evidence (pointer {record.pointer}, verbatim, "
                f"digest {'verified' if record.evidence_intact() else 'MISMATCH'}):"
            )
            lines.append(evidence)
        lines.append(
            "Gaps: " + ("; ".join(gaps) if gaps else "none found.")
        )
        lines.append(
            "Reusable: " + ("no, gaps must be closed first." if gaps else "yes.")
        )
        return AgentResult(
            agent_id=self.agent_id,
            status="explained",
            answer="\n".join(lines),
            citations=[record.id] + [t.id for t in traces],
            simulated_model_calls=1,
            record_id=record.id,
        )
