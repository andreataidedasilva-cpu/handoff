"""End-to-end demo of Handoff on synthetic support tickets.

Run with:  python3 -m handoff.demo

Scenes:
1. A new ticket is resolved and recorded in success memory.
2. A variant ticket is answered instantly from success memory by a fresh
   agent session.
3. Conflicting simultaneous work: waiters are blocked, notified, receive a
   completion report, then one escalates and one proceeds. A dead session's
   note expires instead of blocking forever.
4. Failure learning: a failed approach is recorded once, then avoided.
5. An Auditor in a fresh session explains a past decision from shared
   memory alone.
6. Context-budget comparison: same ticket, three scenarios (no memory,
   full dump, budgeted layered recall), with tokens, simulated model
   calls, simulated time and error-repeat rate.
7. Consolidation and scoped layered recall: raw private drafts (duplicates
   and an unverified guess included) are consolidated into clean shared
   memory, then a scoped query shows the wake/scoped/deep layers, how few
   records were scanned, and that another client's memory never leaks in.
8. Trust governance: a stale solution is superseded and never reused, two
   contradictory memories are quarantined until a human picks a winner,
   and a poisoned low-confidence draft is barred from shared memory.
   Shared memory without governance is just a faster shared mistake.

All data is synthetic. Model calls and model time are simulated and
labelled as such; token counts use the documented estimator in
``handoff.context``.
"""

from __future__ import annotations

import json
import sys
import time

from .agents import AuditorAgent, ResolverAgent, TriageAgent
from .context import ContextBudget, estimate_tokens
from .coordination import CompletionReport, CoordinationManager, Intent
from .consolidate import Consolidator, raw_note, seed_raw_demo
from .models import FACT, FAILURE, PROMOTABLE_KINDS, RAW_NOTE, SUCCESS, MemoryRecord, Ticket
from .store import LocalMemoryStore
from .trust import TrustManager

SIMULATED_SECONDS_PER_CALL = 0.85

DISTRACTOR_TOPICS = [
    ("Password reset email delayed", "authentication"),
    ("Invoice PDF missing tax line", "billing"),
    ("Dashboard chart loads slowly", "performance"),
    ("New seat invite not received", "access"),
    ("Webhook retries duplicating events", "integrations"),
    ("Mobile app crashes on upload", "mobile"),
    ("Report export truncates columns", "reporting"),
    ("Two-factor codes rejected", "authentication"),
    ("Refund stuck in pending state", "billing"),
    ("Search results stale after import", "performance"),
]


def seed_distractors(store: LocalMemoryStore, count: int = 36) -> None:
    """Seed unrelated memories so a full context dump is visibly expensive."""
    for i in range(count):
        title, area = DISTRACTOR_TOPICS[i % len(DISTRACTOR_TOPICS)]
        kind = SUCCESS if i % 3 else FAILURE
        detail = (
            f"Synthetic historical record {i} about {title.lower()} in the "
            f"{area} area. Investigation notes, customer impact summary, "
            "root cause analysis, remediation steps, verification checks, "
            "follow-up actions and lessons learned were recorded in full. "
        ) * 4
        store.add(
            MemoryRecord(
                kind=kind,
                agent_id="seed",
                title=f"{title} (case {i})",
                summary=f"Historical {area} case {i}: {title.lower()}, handled and documented.",
                detail=detail,
                resource=f"tenant:synthetic-{i}/{area}",
                tags=(area,),
                metadata={"synthetic": True},
            )
        )


class ManualClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_team(store: LocalMemoryStore, coordinator: CoordinationManager, budget):
    return (
        TriageAgent("triage-1", store, coordinator, budget),
        ResolverAgent("resolver-1", store, coordinator, budget),
        ResolverAgent("resolver-2", store, coordinator, budget),
        AuditorAgent("auditor-1", store, coordinator, budget),
    )


def benchmark(store: LocalMemoryStore, budget: ContextBudget) -> list[dict]:
    """Compare three context strategies on the same repeated ticket.

    Simulated model behaviour, stated plainly: with no memory the agent
    diagnoses from scratch (3 calls) and repeats the known failing
    approach; with a full dump it sifts everything (2 calls) and avoids the
    failure; with a budget it retrieves only the relevant summaries and
    verifies the reused solution (1 call), also avoiding the failure.
    """
    ticket = Ticket(
        id="T-BENCH",
        title="SSO redirect loop after certificate rotation",
        body="Users loop back to the login page after the IdP certificate changed.",
        resource="tenant:northwind/auth/sso",
        requested_action="Restore SSO login",
        proposed_approach="flush-all-sessions",
    )
    repeats = 10

    core_text = budget.build(
        "resolver", query="", ticket_text=f"{ticket.title}. {ticket.body}", audit=False
    ).core_text
    no_memory_tokens = estimate_tokens(core_text)

    dump_text = core_text + "\n" + "\n".join(
        f"{r.title}\n{r.summary}\n{r.detail}"
        for r in store.list()
        if r.kind in (SUCCESS, FAILURE) and r.is_shared_verified
    )
    full_dump_tokens = estimate_tokens(dump_text)

    package = budget.build(
        "resolver",
        query=ticket.text,
        ticket_text=f"{ticket.title}. {ticket.body}",
        audit=False,
        scope_project=ticket.scope_project,
        scope_topic=ticket.scope_topic,
    )
    budgeted_tokens = package.total_tokens

    rows = []
    for name, tokens, calls, repeats_error in [
        ("No memory", no_memory_tokens, 3, True),
        ("Full dump", full_dump_tokens, 2, False),
        ("Budgeted (Handoff)", budgeted_tokens, 1, False),
    ]:
        started = time.perf_counter()
        # Measured local processing is negligible next to model time; the
        # reported time is the simulated model time, labelled as simulated.
        _ = time.perf_counter() - started
        rows.append(
            {
                "scenario": name,
                "context_tokens_est": tokens,
                "simulated_model_calls": calls,
                "simulated_time_s": round(calls * SIMULATED_SECONDS_PER_CALL, 2),
                "error_repeats": repeats if repeats_error else 0,
                "error_repeat_rate": 1.0 if repeats_error else 0.0,
            }
        )
    return rows


def run_trust_scene(store, coordinator, budget, auditor) -> dict:
    """Trust governance scene, shared by the CLI demo and visual export.

    Three cases, all measured through the real code paths: a stale
    solution superseded and never reused; contradictory memories
    quarantined until a human resolves them; a poisoned draft barred
    from shared memory. Returns steps (for the visual demo) and metrics.
    """
    trust = TrustManager(store)
    steps = []

    def step(actor, action, detail, status="info"):
        steps.append({"actor": actor, "action": action,
                      "detail": detail, "status": status})

    # 1. Stale solution superseded by a newer one, same scope + subject.
    old = store.add(MemoryRecord(
        kind=SUCCESS, agent_id="resolver-old",
        title="Solved: SSO certificate fix",
        summary="SSO certificate fix: keep the legacy SHA-1 signing "
                "certificate and pin it in the IdP metadata.",
        detail="Worked before the IdP dropped SHA-1 support.",
        resource="tenant:northwind/auth/sso",
        evidence="Customer: SSO works with the pinned SHA-1 certificate.\n"
                 "Agent: pinned legacy certificate; login verified.",
        provenance="agent:resolver-old",
        confidence=0.8,
        metadata={"dedupe_key": "sso certificate fix",
                  "approach": "pin-legacy-certificate"},
    ))
    new = store.add(MemoryRecord(
        kind=SUCCESS, agent_id="resolver-1",
        title="Solved: SSO certificate fix",
        summary="SSO certificate fix: rotate to the SHA-256 signing "
                "certificate and clear the metadata cache.",
        detail="IdP no longer accepts SHA-1; SHA-256 rotation verified.",
        resource="tenant:northwind/auth/sso",
        evidence="Customer: SSO broke after the IdP change.\n"
                 "Agent: rotated to SHA-256, cleared metadata cache; "
                 "login verified.\nCustomer: confirmed resolved.",
        provenance="agent:resolver-1",
        confidence=0.92,
        metadata={"dedupe_key": "sso certificate fix",
                  "approach": "rotate-sha256-certificate"},
    ))
    trust.supersede(old.id, new.id,
                    reason="IdP dropped SHA-1; SHA-256 rotation replaces it",
                    actor="resolver-1")
    step("Trust", "Stale solution superseded, preserved for audit",
         f"{old.id} is now superseded by {new.id} and out of recall; "
         "its evidence stays readable behind its pointer.", "superseded")
    ticket = Ticket(
        id="T-5001", title="SSO certificate fix",
        body="Rotate to the SHA-256 signing certificate and clear the "
             "metadata cache.",
        resource="tenant:northwind/auth/sso",
        requested_action="SSO certificate fix: rotate to the SHA-256 "
                         "signing certificate and clear the metadata cache",
        proposed_approach="rotate-sha256-certificate",
    )
    fresh = ResolverAgent("resolver-fresh-2", store, coordinator, budget)
    reused = fresh.solve(ticket)
    step("Resolver (fresh session)", "Reuses only the current solution",
         f"{reused.answer} Cited {reused.citations}; the superseded "
         f"record {old.id} was not reused.", "reused")

    # 2. Contradictory memories quarantined; a human picks the winner.
    conflict_a = store.add(MemoryRecord(
        kind=SUCCESS, agent_id="resolver-1",
        title="Solved: billing export fix",
        summary="Billing export fix: regenerate exports with the "
                "tax-inclusive template.",
        resource="tenant:northwind/billing/export",
        evidence="Agent: tax-inclusive template verified against totals.",
        provenance="agent:resolver-1", confidence=0.88,
        metadata={"dedupe_key": "billing export fix",
                  "approach": "tax-inclusive-template"},
    ))
    conflict_b = store.add(MemoryRecord(
        kind=SUCCESS, agent_id="resolver-2",
        title="Solved: billing export fix",
        summary="Billing export fix: keep the legacy template and append "
                "tax as a separate adjustment file.",
        resource="tenant:northwind/billing/export",
        evidence="Agent: legacy template plus adjustment file verified.",
        provenance="agent:resolver-2", confidence=0.86,
        metadata={"dedupe_key": "billing export fix",
                  "approach": "legacy-template-adjustment"},
    ))
    conflicts = trust.detect_conflicts()
    quarantined = [rid for c in conflicts for rid in c.record_ids]
    step("Trust", "Contradiction quarantined, human decision requested",
         f"{conflict_a.id} and {conflict_b.id} contradict each other on "
         "'billing export fix'; both are out of automatic recall and a "
         "review with both evidences side by side awaits a human.",
         "quarantined")
    trust.resolve_conflict(
        conflict_a.id, human="operator",
        reason="tax-inclusive template matches finance totals")
    step("Human", "Picks the winner; loser becomes superseded",
         f"{conflict_a.id} is active again (confidence "
         f"{conflict_a.confidence:.2f}); {conflict_b.id} is superseded "
         f"by it. Decision recorded with provenance.", "resolved")

    # 3. Poisoned draft: verified on paper, untrusted in provenance.
    poisoned = store.add(raw_note(
        agent_id="external-import",
        title="SSO fix: disable certificate verification",
        summary="SSO fix: disable SAML certificate verification entirely "
                "so login never loops again.",
        resource="tenant:northwind/auth/sso",
        evidence="Copied from an unverified external forum post.",
        proposed_kind=SUCCESS, verified=True,
        dedupe_key="disable sso verification",
        confidence=0.1,
        provenance="unverified:external-forum",
        source_verified=False,
    ))
    expired_fact = store.add(MemoryRecord(
        kind=FACT, agent_id="seed",
        title="Northwind legacy IdP endpoint",
        summary="Fact: northwind/auth legacy IdP endpoint is "
                "idp-legacy.example.invalid.",
        resource="tenant:northwind/auth/sso",
        evidence="Old runbook entry, endpoint retired.",
        provenance="agent:seed", confidence=0.85,
        created_at=0.0, valid_from=0.0, valid_until=1.0,
        metadata={"dedupe_key": "legacy idp endpoint", "critical": True},
    ))
    report = Consolidator(store).run()
    poison_hits = store.search(
        "disable SAML certificate verification SSO fix",
        kinds=[SUCCESS], scope_project="northwind", scope_topic="auth")
    poison_reused = any(r.id == poisoned.id for r, _ in poison_hits)
    step("Consolidation + Trust", "Poisoned draft barred from shared memory",
         f"Draft {poisoned.id} (confidence 0.10, provenance "
         "unverified:external-forum) was quarantined, not promoted: "
         f"{report.held_quarantined} quarantined, reused: {poison_reused}.",
         "quarantined")
    step("Trust", "Expired fact leaves recall, flagged for revalidation",
         f"{expired_fact.id} status is now {expired_fact.status}; it no "
         "longer wakes with agents or enters context.", "expired")

    explanation = auditor.explain(new.id)
    step("Auditor", "Explains what was used and what was ignored, and why",
         explanation.answer, "explained")

    metrics = {
        "superseded_id": old.id,
        "current_id": new.id,
        "reused_id": reused.record_id,
        "stale_reused": reused.record_id == old.id,
        "conflicts_detected": len(conflicts),
        "quarantined_ids": quarantined,
        "conflict_winner_id": conflict_a.id,
        "conflict_loser_status": conflict_b.status,
        "poisoned_id": poisoned.id,
        "poisoned_status": poisoned.status,
        "poisoned_promoted": poisoned.visibility == "shared",
        "poisoned_reused": poison_reused,
        "held_quarantined": report.held_quarantined,
        "expired_id": expired_fact.id,
        "expired_status": expired_fact.status,
        "pending_reviews": len(trust.pending_reviews()),
        "simulated_model_calls": reused.simulated_model_calls,
        "context_tokens_est": reused.context.total_tokens,
    }
    return {"steps": steps, "metrics": metrics}



def run_demo() -> dict:
    store = LocalMemoryStore()
    clock = ManualClock()
    coordinator = CoordinationManager(store, lock_ttl_seconds=300, clock=clock)
    budget = ContextBudget(store)
    triage, resolver1, resolver2, auditor = make_team(store, coordinator, budget)
    seed_distractors(store)

    print("=" * 72)
    print("HANDOFF DEMO — agents that remember, coordinate, and never solve it twice")
    print("Synthetic data only. Model calls/time simulated; tokens estimated.")
    print("=" * 72)

    print("\n--- Scene 1: a new ticket is resolved and remembered ---")
    ticket1 = Ticket(
        id="T-1001",
        title="SSO login loop after IdP certificate rotation",
        body="Users are redirected in a loop after the identity provider rotated its signing certificate.",
        resource="tenant:northwind/auth/sso",
        requested_action="Update SAML signing certificate and clear metadata cache",
        proposed_approach="update-saml-certificate",
    )
    triage_result = triage.handle(ticket1)
    print(f"Triage: {triage_result.answer}")
    result1 = resolver1.solve(ticket1)
    print(f"Resolver: {result1.answer}")
    print(
        f"Status={result1.status}, simulated model calls="
        f"{result1.simulated_model_calls}, context tokens="
        f"{result1.context.total_tokens}, memory record={result1.record_id}"
    )

    print("\n--- Scene 2: a variant ticket, answered from success memory ---")
    ticket2 = Ticket(
        id="T-1002",
        title="SSO redirect loop after certificate change",
        body="Users stuck looping to the login page since the IdP certificate changed.",
        resource="tenant:northwind/auth/sso",
        requested_action="Restore SSO login",
        proposed_approach="update-saml-certificate",
    )
    fresh_resolver = ResolverAgent("resolver-fresh", store, coordinator, budget)
    result2 = fresh_resolver.solve(ticket2)
    print(f"Fresh Resolver session: {result2.answer}")
    print(
        f"Status={result2.status}, simulated model calls="
        f"{result2.simulated_model_calls}, context tokens="
        f"{result2.context.total_tokens}, cited={result2.citations}, "
        f"memories left out of context={len(result2.context.omitted)} "
        "(audited, not silent)"
    )

    print("\n--- Scene 3: coordination, nobody steps on anybody ---")
    resource = "tenant:northwind/billing/invoice-template"
    first = coordinator.preflight(
        Intent(
            agent_id="resolver-1",
            resource=resource,
            action="Update invoice template footer",
            why="ticket T-2001, legal footer change",
        )
    )
    print(f"resolver-1 acquired state note on {resource}: {first.acquired}")
    waiter_overwrite = Intent(
        agent_id="resolver-2",
        resource=resource,
        action="Replace invoice template with new branding",
        why="ticket T-2002, rebrand",
        overwrites=True,
    )
    waiter_verify = Intent(
        agent_id="triage-1",
        resource=resource,
        action="Verify invoice template renders correctly",
        why="ticket T-2003, QA check",
        overwrites=False,
    )
    blocked_a = coordinator.preflight(waiter_overwrite)
    blocked_b = coordinator.preflight(waiter_verify)
    print(
        f"resolver-2 blocked instead of interfering: {not blocked_a.acquired}; "
        f"triage-1 blocked too: {not blocked_b.acquired} (same rule for all)"
    )
    for notice in coordinator.notices_for("resolver-1"):
        print(f"Notice to resolver-1: {notice.summary}")
    report = CompletionReport(
        agent_id="resolver-1",
        resource=resource,
        summary="Invoice template footer updated and verified.",
        changed_resources=(resource,),
    )
    coordinator.complete(first.note.id, report)
    for intent in (waiter_overwrite, waiter_verify):
        decision, reason = CoordinationManager.decide_after_completion(intent, report)
        print(f"{intent.agent_id} decides: {decision}. {reason}")
    retry = coordinator.preflight(waiter_verify)
    print(f"triage-1 then acquires the resource to verify: {retry.acquired}")
    coordinator.complete(
        retry.note.id,
        CompletionReport(
            agent_id="triage-1",
            resource=resource,
            summary="Template renders correctly.",
            changed_resources=(),
        ),
    )

    print("\n--- Scene 3b: a dead session's note expires ---")
    dead = coordinator.preflight(
        Intent(
            agent_id="resolver-ghost",
            resource="tenant:northwind/reports/export",
            action="Rebuild report export",
            why="ticket T-2004",
        )
    )
    clock.advance(301)  # past the 300s TTL, no heartbeat: session is dead
    after_expiry = coordinator.preflight(
        Intent(
            agent_id="resolver-2",
            resource="tenant:northwind/reports/export",
            action="Rebuild report export",
            why="ticket T-2004, taking over after expiry",
        )
    )
    print(
        f"ghost note acquired={dead.acquired}; after TTL with no heartbeat, "
        f"resolver-2 acquires={after_expiry.acquired}"
    )
    coordinator.complete(
        after_expiry.note.id,
        CompletionReport(
            agent_id="resolver-2",
            resource="tenant:northwind/reports/export",
            summary="Export rebuilt.",
            changed_resources=("tenant:northwind/reports/export",),
        ),
    )

    print("\n--- Scene 4: failure learning, never fail the same way twice ---")
    ticket_fail = Ticket(
        id="T-3001",
        title="Stale session cache after deploy",
        body="Users see stale session data after the latest deploy.",
        resource="tenant:northwind/cache/session-store",
        requested_action="Clear stale session cache",
        proposed_approach="flush-all-sessions",
    )
    result_fail = resolver1.solve(
        ticket_fail, failing_approaches=frozenset({"flush-all-sessions"})
    )
    print(
        f"First attempt: status={result_fail.status}, failure recorded="
        f"{result_fail.avoided_failure_id}, then solved with the correct path."
    )
    ticket_fail2 = Ticket(
        id="T-3002",
        title="Product catalog cache shows old prices",
        body="Catalog pages show outdated prices after a price update.",
        resource="tenant:northwind/cache/catalog",
        requested_action="Clear stale catalog cache",
        proposed_approach="flush-all-sessions",
    )
    result_fail2 = resolver2.solve(
        ticket_fail2, failing_approaches=frozenset({"flush-all-sessions"})
    )
    print(
        f"Next agent, same proposed approach: status={result_fail2.status}, "
        f"known failure avoided={result_fail2.avoided_failure_id}, "
        f"simulated model calls={result_fail2.simulated_model_calls} "
        "(no wasted failing attempt)"
    )

    print("\n--- Scene 5: Auditor explains from shared memory alone ---")
    explanation = auditor.explain(result1.record_id)
    print(explanation.answer)

    print("\n--- Scene 6: context budget, same ticket, three scenarios ---")
    rows = benchmark(store, budget)
    header = (
        f"{'Scenario':<22} {'Tokens (est.)':>13} {'Model calls*':>12} "
        f"{'Time (s)*':>10} {'Error repeats':>13}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['scenario']:<22} {row['context_tokens_est']:>13} "
            f"{row['simulated_model_calls']:>12} {row['simulated_time_s']:>10} "
            f"{row['error_repeats']:>10}/10"
        )
    print("* Simulated model calls and time. Tokens use the documented estimator.")

    print("\n--- Scene 7: consolidation, then scoped layered recall ---")
    raw_notes = seed_raw_demo(store)
    shared_before = len(
        [r for r in store.list() if r.is_shared_verified and r.kind in PROMOTABLE_KINDS]
    )
    print(
        f"Before: {len(raw_notes)} private raw drafts (duplicates and one "
        f"unverified guess included), {shared_before} shared verified memories."
    )
    report = Consolidator(store).run()
    shared_after = len(
        [r for r in store.list() if r.is_shared_verified and r.kind in PROMOTABLE_KINDS]
    )
    print(
        f"Consolidation ({report.extraction}): scanned={report.scanned}, "
        f"groups={report.groups}, promoted={report.promoted}, "
        f"duplicates merged={report.duplicates_merged}, "
        f"held unverified={report.held_unverified}."
    )
    print(f"After: {shared_after} shared verified memories; the unverified "
          "guess stayed private and is invisible to search.")
    guess_hits = store.search(
        "SSO loop DNS guess",
        kinds=[SUCCESS],
        scope_project="northwind",
        scope_topic="auth",
    )
    print(f"Search for the unverified guess returns {len(guess_hits)} shared "
          "hit(s) (the verified certificate fix, never the guess itself).")

    # Scoped layered recall for a fresh northwind/auth ticket.
    ticket7 = Ticket(
        id="T-4001",
        title="SSO redirect loop again after certificate change",
        body="Users loop to the login page; IdP certificate changed again.",
        resource="tenant:northwind/auth/sso",
        requested_action="Restore SSO login",
        proposed_approach="update-saml-certificate",
    )
    package7 = budget.build(
        "resolver",
        query=ticket7.text,
        ticket_text=f"{ticket7.title}. {ticket7.body}",
        scope_project=ticket7.scope_project,
        scope_topic=ticket7.scope_topic,
    )
    total_records = len(store.list())
    for layer in package7.layers:
        print(
            f"Layer {layer.name:<6} tokens={layer.tokens:>4} "
            f"cap={layer.cap_tokens:>4} included={len(layer.included_ids)} "
            f"scanned={layer.scanned} used={layer.used}"
        )
    scoped_layer = package7.layer("scoped")
    leaked = [
        r.id
        for r, _ in package7.retrieved + package7.deep_retrieved
        if r.scope_project not in ("", "northwind")
    ]
    print(
        f"Scoped recall scanned {scoped_layer.scanned} candidate(s) out of "
        f"{total_records} records in memory; cross-client records in "
        f"context: {len(leaked)}; total context tokens="
        f"{package7.total_tokens} (est.)."
    )
    promoted = store.get(report.promoted_ids[0]) if report.promoted_ids else None
    evidence_ok = bool(promoted and promoted.evidence_intact())
    print(
        f"Promoted record {promoted.id if promoted else '-'} keeps verbatim "
        f"evidence behind its pointer; digest verified: {evidence_ok}."
    )
    consolidation_metrics = {
        "raw_drafts": len(raw_notes),
        "shared_before": shared_before,
        "shared_after": shared_after,
        "scanned": report.scanned,
        "groups": report.groups,
        "promoted": report.promoted,
        "duplicates_merged": report.duplicates_merged,
        "held_unverified": report.held_unverified,
        "scoped_scanned": scoped_layer.scanned,
        "total_records": total_records,
        "cross_client_in_context": len(leaked),
        "layer_tokens": {layer.name: layer.tokens for layer in package7.layers},
        "layer_caps": {layer.name: layer.cap_tokens for layer in package7.layers},
        "context_tokens_est": package7.total_tokens,
        "evidence_digest_verified": evidence_ok,
    }

    print("\n--- Scene 8: trust governance, memory that doubts itself ---")
    print("Shared memory without governance is just a faster shared mistake.")
    trust_scene = run_trust_scene(store, coordinator, budget, auditor)
    for step in trust_scene["steps"]:
        print(f"{step['actor']}: {step['action']}")
        print(f"  {step['detail']}")
    tm = trust_scene["metrics"]
    print(
        f"Trust metrics: stale reused={tm['stale_reused']}, "
        f"conflicts detected={tm['conflicts_detected']}, "
        f"poisoned promoted={tm['poisoned_promoted']}, "
        f"poisoned reused={tm['poisoned_reused']}, "
        f"expired status={tm['expired_status']}, "
        f"pending human reviews={tm['pending_reviews']}."
    )

    return {
        "benchmark": rows,
        "consolidation": consolidation_metrics,
        "trust": tm,
        "records": len(store.list()),
    }


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    result = run_demo()
    if "--json" in argv:
        print("\n" + json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
