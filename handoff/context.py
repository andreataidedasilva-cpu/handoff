"""The context budget and layered recall: remember everything, carry little.

Shared memory without a budget becomes a context dump. The agent remembers
everything and pays for all of it on every session. Handoff recalls memory
in layers, each with its own hard token cap:

- **Wake layer** (always present, tiny): who the agent is, which
  client/project and topic it is working in, and the critical verified
  facts for that scope. This is the only memory an agent wakes up with.
- **Fixed core**: role card, protocol rules, current-state summary and the
  ticket, under a per-role cap (role-minimum context: Triage and Auditor
  carry less than Resolver).
- **Scoped recall** (on demand): success/failure/fact/decision memories
  from the ticket's own scope -- same client/project, same topic --
  filtered by scope before relevance, bounded by top-k, a token cap and a
  relevance floor. Another client's memory is never even scored.
- **Deep recall** (only when needed): if scoped recall finds nothing
  strong enough, search the rest of the same client/project across topics,
  under its own smaller cap. Deep recall never crosses into another
  client/project.

Retrieved memories enter as distilled summaries plus pointers; the full
record and verbatim evidence stay behind the pointer. Nothing is truncated
or omitted silently: every package writes an audit record of exactly what
entered each layer, what it cost in tokens, and what was left out and why.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import CONTEXT_AUDIT, FACT, RECALL_KINDS, MemoryRecord
from .store import MemoryStore


def estimate_tokens(text: str) -> int:
    """Approximate token count.

    No tokenizer dependency: English text averages roughly four characters
    per token for common BPE tokenizers, so we estimate
    ``ceil(len(text) / 4)``. It is an estimate for budgeting and comparison,
    labelled as such wherever numbers are reported.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


@dataclass(frozen=True)
class RoleBudget:
    core_cap_tokens: int
    retrieval_cap_tokens: int
    top_k: int
    relevance_floor: float
    # Layered-recall caps (v1). The wake layer is deliberately tiny.
    wake_cap_tokens: int = 160
    deep_cap_tokens: int = 300
    deep_top_k: int = 2


# Reference fixed-core cap for the demo is 1,500-2,500 tokens for the
# Resolver; Triage and Auditor deliberately carry less.
ROLE_BUDGETS: dict[str, RoleBudget] = {
    "triage": RoleBudget(
        core_cap_tokens=800,
        retrieval_cap_tokens=400,
        top_k=2,
        relevance_floor=0.15,
        wake_cap_tokens=120,
        deep_cap_tokens=200,
        deep_top_k=1,
    ),
    "resolver": RoleBudget(
        core_cap_tokens=2000,
        retrieval_cap_tokens=1200,
        top_k=5,
        relevance_floor=0.15,
        wake_cap_tokens=200,
        deep_cap_tokens=300,
        deep_top_k=2,
    ),
    "auditor": RoleBudget(
        core_cap_tokens=1000,
        retrieval_cap_tokens=800,
        top_k=3,
        relevance_floor=0.10,
        wake_cap_tokens=160,
        deep_cap_tokens=240,
        deep_top_k=2,
    ),
}

ROLE_CARDS: dict[str, str] = {
    "triage": (
        "You are the Triage agent. Classify the ticket, search shared memory "
        "before answering, and reuse a prior solution when one matches. "
        "Escalate to a human when context is missing instead of inventing it."
    ),
    "resolver": (
        "You are the Resolver agent. Read state notes and failure records "
        "before executing, write your own state note, solve the ticket, and "
        "record the solution, evidence and decision trace in shared memory."
    ),
    "auditor": (
        "You are the Auditor agent. You start with no local history. Explain "
        "from shared memory alone why a decision was made, flag gaps, and "
        "say whether the solution is safe to reuse."
    ),
}

PROTOCOL_RULES = (
    "Coordination protocol, symmetric for every agent: read state notes and "
    "relevant failure records before executing; write a specific state note "
    "(what, exactly which resource, why); never interfere with blocked "
    "work; on completion, release the note and send waiters a current-state "
    "report; waiters proceed only if there is no conflict, otherwise they "
    "escalate to the human."
)


@dataclass
class LayerReport:
    """What one recall layer contributed, and what it cost."""

    name: str  # wake | core | scoped | deep
    tokens: int = 0
    cap_tokens: int = 0
    included_ids: list[str] = field(default_factory=list)
    scanned: int = 0  # records actually scored in this layer
    used: bool = True  # False for deep recall when scoped recall sufficed


@dataclass
class ContextPackage:
    role: str
    core_text: str
    retrieved: list[tuple[MemoryRecord, float]] = field(default_factory=list)
    core_tokens: int = 0
    retrieval_tokens: int = 0
    omitted: list[dict] = field(default_factory=list)
    truncated: bool = False
    wake_text: str = ""
    wake_tokens: int = 0
    deep_retrieved: list[tuple[MemoryRecord, float]] = field(default_factory=list)
    deep_tokens: int = 0
    layers: list[LayerReport] = field(default_factory=list)
    scope_project: str = ""
    scope_topic: str = ""

    @property
    def total_tokens(self) -> int:
        return (
            self.wake_tokens
            + self.core_tokens
            + self.retrieval_tokens
            + self.deep_tokens
        )

    def layer(self, name: str) -> LayerReport | None:
        for report in self.layers:
            if report.name == name:
                return report
        return None

    def render(self) -> str:
        lines = []
        if self.wake_text:
            lines += [self.wake_text, ""]
        lines += [self.core_text, "", "Scoped shared memory (summary + pointer):"]
        for record, score in self.retrieved:
            lines.append(
                f"- [{record.kind}] {record.summary} "
                f"(pointer: {record.pointer}, relevance: {score:.2f})"
            )
        if self.deep_retrieved:
            lines += ["", "Deep recall, same client/project, other topics:"]
            for record, score in self.deep_retrieved:
                lines.append(
                    f"- [{record.kind}] {record.summary} "
                    f"(pointer: {record.pointer}, relevance: {score:.2f})"
                )
        return "\n".join(lines)


class ContextBudget:
    """Builds layered, budgeted context packages and audits every one."""

    def __init__(
        self,
        store: MemoryStore,
        budgets: dict[str, RoleBudget] | None = None,
    ) -> None:
        self.store = store
        self.budgets = budgets or ROLE_BUDGETS

    # -- wake layer ------------------------------------------------------------
    def _wake_layer(
        self,
        role: str,
        budget: RoleBudget,
        scope_project: str,
        scope_topic: str,
        omitted: list[dict],
    ) -> tuple[str, LayerReport]:
        scope_label = (
            f"{scope_project}/{scope_topic}" if scope_project else "unscoped"
        )
        lines = [f"Agent: {role}. Scope: {scope_label}."]
        included: list[str] = []
        # Critical facts for this scope only, most recent first, until cap.
        facts = [
            r
            for r in self.store.list(
                FACT,
                scope_project=scope_project or None,
                scope_topic=scope_topic or None,
            )
            if r.is_recallable() and r.metadata.get("critical")
        ]
        facts.sort(key=lambda r: r.created_at, reverse=True)
        for fact in facts:
            entry = f"Critical fact: {fact.summary} (pointer: {fact.pointer})"
            if estimate_tokens("\n".join(lines + [entry])) > budget.wake_cap_tokens:
                omitted.append(
                    {"id": fact.id, "reason": "over wake-layer token cap"}
                )
                continue
            lines.append(entry)
            included.append(fact.id)
        text = "\n".join(lines)
        if estimate_tokens(text) > budget.wake_cap_tokens:
            omitted.append(
                {
                    "id": "wake-layer",
                    "reason": "wake layer over cap, truncated",
                    "omitted_chars": len(text) - budget.wake_cap_tokens * 4,
                }
            )
            text = text[: budget.wake_cap_tokens * 4]
        return text, LayerReport(
            name="wake",
            tokens=estimate_tokens(text),
            cap_tokens=budget.wake_cap_tokens,
            included_ids=included,
            scanned=len(facts),
        )

    # -- one retrieval layer ---------------------------------------------------
    def _retrieve(
        self,
        *,
        layer_name: str,
        query: str,
        cap_tokens: int,
        top_k: int,
        relevance_floor: float,
        scope_project: str | None,
        scope_topic: str | None,
        exclude_ids: set[str],
        omitted: list[dict],
    ) -> tuple[list[tuple[MemoryRecord, float]], int, LayerReport]:
        candidates = self.store.search(
            query,
            kinds=RECALL_KINDS,
            limit=50,
            scope_project=scope_project,
            scope_topic=scope_topic,
        )
        scanned = getattr(self.store, "last_search_scanned", len(candidates))
        retrieved: list[tuple[MemoryRecord, float]] = []
        tokens = 0
        for record, score in candidates:
            if record.id in exclude_ids:
                continue
            entry = f"[{record.kind}] {record.summary} (pointer: {record.pointer})"
            entry_tokens = estimate_tokens(entry)
            if score < relevance_floor:
                omitted.append(
                    {
                        "id": record.id,
                        "layer": layer_name,
                        "reason": "below relevance floor",
                        "score": score,
                    }
                )
            elif len(retrieved) >= top_k:
                omitted.append(
                    {
                        "id": record.id,
                        "layer": layer_name,
                        "reason": "over top-k",
                        "score": score,
                    }
                )
            elif tokens + entry_tokens > cap_tokens:
                omitted.append(
                    {
                        "id": record.id,
                        "layer": layer_name,
                        "reason": "over retrieval token cap",
                        "score": score,
                    }
                )
            else:
                retrieved.append((record, score))
                tokens += entry_tokens
        report = LayerReport(
            name=layer_name,
            tokens=tokens,
            cap_tokens=cap_tokens,
            included_ids=[r.id for r, _ in retrieved],
            scanned=scanned,
        )
        return retrieved, tokens, report

    def build(
        self,
        role: str,
        query: str,
        state_summary: str = "",
        ticket_text: str = "",
        audit: bool = True,
        scope_project: str = "",
        scope_topic: str = "",
        allow_deep: bool = True,
    ) -> ContextPackage:
        budget = self.budgets[role]
        omitted: list[dict] = []

        wake_text, wake_report = self._wake_layer(
            role, budget, scope_project, scope_topic, omitted
        )

        core = "\n".join(
            part
            for part in [ROLE_CARDS[role], PROTOCOL_RULES, state_summary, ticket_text]
            if part
        )
        truncated = False
        if estimate_tokens(core) > budget.core_cap_tokens:
            # Hard cap, never silent: the audit records the cut.
            keep_chars = budget.core_cap_tokens * 4
            omitted.append(
                {
                    "id": "fixed-core",
                    "reason": "core over cap, truncated",
                    "omitted_chars": len(core) - keep_chars,
                }
            )
            core = core[:keep_chars]
            truncated = True
        core_report = LayerReport(
            name="core",
            tokens=estimate_tokens(core),
            cap_tokens=budget.core_cap_tokens,
        )

        # Scoped recall: same client/project and topic, filtered before
        # relevance. Unscoped tickets fall back to an unscoped search.
        retrieved, retrieval_tokens, scoped_report = self._retrieve(
            layer_name="scoped",
            query=query,
            cap_tokens=budget.retrieval_cap_tokens,
            top_k=budget.top_k,
            relevance_floor=budget.relevance_floor,
            scope_project=scope_project or None,
            scope_topic=scope_topic or None,
            exclude_ids=set(wake_report.included_ids),
            omitted=omitted,
        )

        # Deep recall only when scoped recall found nothing strong, and
        # only across topics inside the same client/project -- never into
        # another client's memory.
        deep_retrieved: list[tuple[MemoryRecord, float]] = []
        deep_tokens = 0
        deep_report = LayerReport(
            name="deep", cap_tokens=budget.deep_cap_tokens, used=False
        )
        scoped_sufficient = bool(retrieved) and retrieved[0][1] >= max(
            budget.relevance_floor, 0.25
        )
        if allow_deep and scope_project and scope_topic and not scoped_sufficient:
            deep_retrieved, deep_tokens, deep_report = self._retrieve(
                layer_name="deep",
                query=query,
                cap_tokens=budget.deep_cap_tokens,
                top_k=budget.deep_top_k,
                relevance_floor=budget.relevance_floor,
                scope_project=scope_project,
                scope_topic=None,
                exclude_ids=set(wake_report.included_ids)
                | {r.id for r, _ in retrieved},
                omitted=omitted,
            )
            # Same-topic records were already considered in scoped recall.
            deep_retrieved = [
                (r, s) for r, s in deep_retrieved if r.scope_topic != scope_topic
            ]
            deep_tokens = sum(
                estimate_tokens(f"[{r.kind}] {r.summary} (pointer: {r.pointer})")
                for r, _ in deep_retrieved
            )
            deep_report.tokens = deep_tokens
            deep_report.included_ids = [r.id for r, _ in deep_retrieved]
            deep_report.used = True

        # Trust governance is never silent either: same-scope memories
        # kept out by supersession, quarantine, expiry or low confidence
        # are named in the audit with their reasons.
        for record in self.store.list(
            scope_project=scope_project or None,
            scope_topic=scope_topic or None,
        ):
            if record.kind not in RECALL_KINDS:
                continue
            reasons = record.trust_reasons()
            # Private/unverified drafts are consolidation's business, not
            # a trust exclusion worth auditing here.
            reasons = [
                r for r in reasons
                if not r.startswith(("private draft", "unverified"))
            ]
            if reasons:
                omitted.append(
                    {
                        "id": record.id,
                        "layer": "trust",
                        "reason": "not recallable: " + "; ".join(reasons),
                    }
                )

        package = ContextPackage(
            role=role,
            core_text=core,
            retrieved=retrieved,
            core_tokens=estimate_tokens(core),
            retrieval_tokens=retrieval_tokens,
            omitted=omitted,
            truncated=truncated,
            wake_text=wake_text,
            wake_tokens=wake_report.tokens,
            deep_retrieved=deep_retrieved,
            deep_tokens=deep_tokens,
            layers=[wake_report, core_report, scoped_report, deep_report],
            scope_project=scope_project,
            scope_topic=scope_topic,
        )
        if audit:
            self.store.add(
                MemoryRecord(
                    kind=CONTEXT_AUDIT,
                    agent_id=role,
                    title=f"Context package for {role}",
                    summary=(
                        f"{package.total_tokens} tokens "
                        f"(wake {package.wake_tokens}, core "
                        f"{package.core_tokens}, scoped "
                        f"{package.retrieval_tokens}, deep "
                        f"{package.deep_tokens}); "
                        f"{len(retrieved) + len(deep_retrieved)} memories "
                        f"in, {len(omitted)} left out."
                    ),
                    detail=package.render(),
                    scope_project=scope_project,
                    scope_topic=scope_topic,
                    metadata={
                        "role": role,
                        "scope_project": scope_project,
                        "scope_topic": scope_topic,
                        "wake_tokens": package.wake_tokens,
                        "core_tokens": package.core_tokens,
                        "retrieval_tokens": package.retrieval_tokens,
                        "deep_tokens": package.deep_tokens,
                        "total_tokens": package.total_tokens,
                        "layers": [
                            {
                                "name": layer.name,
                                "tokens": layer.tokens,
                                "cap_tokens": layer.cap_tokens,
                                "included_ids": layer.included_ids,
                                "scanned": layer.scanned,
                                "used": layer.used,
                            }
                            for layer in package.layers
                        ],
                        "included_ids": [r.id for r, _ in retrieved]
                        + [r.id for r, _ in deep_retrieved],
                        "omitted": omitted,
                        "truncated": truncated,
                    },
                )
            )
        return package
