"""Live Meko demo: the three agents running on a real Meko datapack.

Unlike ``handoff.demo`` (local store, fully offline), this mode points
Triage, Resolver and Auditor at a live Meko datapack through
``MekoMemoryStore``. Every phase uses a *fresh* store instance (new MCP
session and conversation), so reuse and audit provably come from Meko
recall, not from anything held in this process:

1. Triage classifies a new synthetic ticket; Meko recall finds nothing.
2. Resolver solves it under the coordination protocol. Its first,
   deliberately failing approach is recorded as failure memory; the
   success and failure records are promoted into Meko shared knowledge,
   the state note and decision trace stay private memories.
3. A fresh Resolver gets the same problem and reuses the solution from
   Meko shared knowledge with 0 solver calls.
4. A fresh Resolver on a different ticket proposing the same dead-end
   approach is stopped by the failure record recalled from Meko.
5. A fresh Auditor explains the decision from Meko records alone.
6. The run evidence is stored as a Meko artifact and read back with a
   digest check; datapack counts are read before and after.

All tickets are synthetic and scoped to a unique per-run tenant, so runs
never interfere with each other or with earlier records. The solver is
the deterministic stand-in (simulated calls, labelled); combine with
``handoff.llm`` for real model calls. Credentials come from the
environment only::

    export MEKO_API_KEY=<your key>          # never commit it
    export MEKO_DATAPACK_ID=<your datapack>
    python3 -m handoff.live_demo --out benchmark/live_meko_results.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Optional

from .agents import AuditorAgent, ResolverAgent, TriageAgent
from .context import ContextBudget
from .coordination import CoordinationManager
from .meko import MekoMemoryStore
from .models import STATE, MemoryRecord, Ticket, ensure_id_counter_above

FAILING_APPROACH = "restart-everything"


def _agents(store):
    coordinator = CoordinationManager(store)
    budget = ContextBudget(store)
    return coordinator, budget


def _record_ref(store, record_id: str) -> dict:
    record = store.get(record_id)
    if record is None:
        return {"handoff_id": record_id, "found_in_meko": False}
    return {
        "handoff_id": record.id,
        "meko_memory_id": record.metadata.get("meko_memory_id"),
        "kind": record.kind,
        "promoted_to_shared_knowledge": bool(
            record.metadata.get("meko_promoted")),
        "found_in_meko": True,
    }


def run_live_demo(
    store_factory: Callable[[], MekoMemoryStore],
    run_id: Optional[str] = None,
    sleeper: Callable[[float], None] = time.sleep,
    reuse_retries: int = 5,
) -> dict:
    """Run the five phases; ``store_factory`` must return a fresh store
    (new session) per call, all pointing at the same datapack."""
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    tenant = f"live-{run_id}"
    started = datetime.now(timezone.utc).isoformat()

    probe = store_factory()
    counts_before = _counts(probe.describe_datapack())
    # New record ids must not collide with records already in the datapack.
    ensure_id_counter_above(r.id for r in probe.list())

    ticket_a = Ticket(
        id=f"LIVE-{run_id}-A",
        title="SSO login loop after IdP certificate rotation",
        body="Users are redirected in a loop after the identity provider "
             "rotated its signing certificate (synthetic live-demo ticket).",
        resource=f"tenant:{tenant}/auth/sso",
        requested_action="Update SAML signing certificate and clear "
                         "metadata cache",
        proposed_approach=FAILING_APPROACH,
    )
    ticket_b = Ticket(
        id=f"LIVE-{run_id}-B",
        title="Billing export timeout after queue saturation",
        body="Nightly billing export times out when the job queue "
             "saturates (synthetic live-demo ticket).",
        resource=f"tenant:{tenant}/billing/export",
        requested_action="Drain the export queue and raise its worker cap",
        proposed_approach=FAILING_APPROACH,
    )

    # Phase 1+2: Triage, then Resolver (failing approach -> failure memory).
    store = store_factory()
    coordinator, budget = _agents(store)
    triage = TriageAgent("triage-live", store, coordinator, budget)
    triage_result = triage.handle(ticket_a)
    resolver = ResolverAgent("resolver-live", store, coordinator, budget)
    solved = resolver.solve(
        ticket_a, failing_approaches=frozenset({FAILING_APPROACH}))
    success_id = solved.record_id
    failure_id = solved.avoided_failure_id
    state_notes = [r for r in store.list(STATE)
                   if r.scope_project == tenant]
    # Coordination completion is an in-process mutation; persist the
    # completion report as its own private state record so the Meko
    # datapack itself shows the note was released, not left active.
    completion = store.add(MemoryRecord(
        kind=STATE,
        agent_id="resolver-live",
        title=f"State note completed for {ticket_a.resource}",
        summary=f"Ticket {ticket_a.id} solved; coordination note released.",
        detail="Completion report persisted to Meko so waiters and auditors "
               "can see the resource is free.",
        resource=ticket_a.resource,
        metadata={"status": "completed", "synthetic": True,
                  "run_id": run_id, "ticket_id": ticket_a.id},
    ))
    conversations = [store.conversation_id]

    # Phase 3: fresh Resolver reuses from Meko shared knowledge, 0 calls.
    # Knowledge indexing can lag promotion briefly; retry with fresh
    # sessions rather than declaring absence from one empty search.
    reused = None
    reuse_store = None
    for attempt in range(reuse_retries):
        reuse_store = store_factory()
        coord, bud = _agents(reuse_store)
        fresh = ResolverAgent("resolver-fresh", reuse_store, coord, bud)
        reused = fresh.solve(ticket_a)
        if reused.status == "reused":
            break
        if attempt + 1 < reuse_retries:
            sleeper(2.0)
    conversations.append(reuse_store.conversation_id)

    # Phase 4: fresh Resolver, different ticket, same dead-end approach.
    store_b = store_factory()
    coord_b, bud_b = _agents(store_b)
    resolver_b = ResolverAgent("resolver-live-b", store_b, coord_b, bud_b)
    avoided = resolver_b.solve(
        ticket_b, failing_approaches=frozenset({FAILING_APPROACH}))
    conversations.append(store_b.conversation_id)

    # Phase 5: fresh Auditor explains from Meko records alone.
    audit_store = store_factory()
    coord_a, bud_a = _agents(audit_store)
    auditor = AuditorAgent("auditor-live", audit_store, coord_a, bud_a)
    explained = auditor.explain(success_id)
    conversations.append(audit_store.conversation_id)

    # Phase 6: evidence artifact round-trip + verification reads.
    verify = store_factory()
    evidence = {
        "run_id": run_id,
        "tenant_scope": tenant,
        "success_record": success_id,
        "failure_record": failure_id,
        "reuse_status": reused.status,
        "reuse_solver_calls": reused.simulated_model_calls,
        "avoided_failure_id": avoided.avoided_failure_id,
        "synthetic": True,
    }
    evidence_bytes = json.dumps(evidence, sort_keys=True).encode("utf-8")
    artifact = verify.put_artifact(
        f"live-meko-run-{run_id}.json", evidence_bytes)
    artifact_hash = artifact.get("content_hash") or hashlib.sha256(
        evidence_bytes).hexdigest()
    read_back = verify.get_artifact(artifact_hash)
    run_records = [r for r in verify.list() if r.scope_project == tenant]
    counts_after = _counts(verify.describe_datapack())
    conversations.append(verify.conversation_id)

    result = {
        "mode": "live-meko",
        "run_id": run_id,
        "started_at_utc": started,
        "datapack_id": verify.datapack_id,
        "tenant_scope": tenant,
        "synthetic_data_only": True,
        "solver": "deterministic stand-in (simulated calls, labelled)",
        "conversation_ids": [c for c in conversations if c],
        "datapack_counts_before": counts_before,
        "datapack_counts_after": counts_after,
        "phases": {
            "triage_new_ticket": {
                "status": triage_result.status,
                "answer": triage_result.answer,
            },
            "resolver_solves_and_remembers": {
                "status": solved.status,
                "simulated_model_calls": solved.simulated_model_calls,
                "success": _record_ref(verify, success_id),
                "failure": _record_ref(verify, failure_id),
                "state_notes_private": [
                    _record_ref(verify, n.id) for n in state_notes],
                "completion_state": _record_ref(verify, completion.id),
            },
            "fresh_resolver_reuses": {
                "status": reused.status,
                "solver_calls": reused.simulated_model_calls,
                "citations": reused.citations,
                "answer": reused.answer,
            },
            "fresh_resolver_avoids_failure": {
                "status": avoided.status,
                "avoided_failure_id": avoided.avoided_failure_id,
                "success": _record_ref(verify, avoided.record_id),
            },
            "fresh_auditor_explains": {
                "status": explained.status,
                "citations": explained.citations,
                "gaps_none": "Gaps: none found." in explained.answer,
                "evidence_digest_verified":
                    "digest verified" in explained.answer,
            },
        },
        "artifact": {
            "filename": f"live-meko-run-{run_id}.json",
            "content_hash_sha256": artifact_hash,
            "read_back_byte_exact": read_back == evidence_bytes,
        },
        "verification": {
            "records_in_run_scope": len(run_records),
            "record_kinds": sorted({r.kind for r in run_records}),
            "record_kind_counts": {
                kind: sum(1 for r in run_records if r.kind == kind)
                for kind in sorted({r.kind for r in run_records})},
            "success_found_by_meko_id": _found_by_meko_id(
                verify, success_id),
            "reuse_zero_solver_calls": reused.simulated_model_calls == 0,
            "failure_avoided_matches_recorded":
                avoided.avoided_failure_id == failure_id,
        },
    }
    result["ok"] = bool(
        triage_result.status == "classified"
        and solved.status == "solved"
        and reused.status == "reused"
        and reused.simulated_model_calls == 0
        and avoided.avoided_failure_id == failure_id
        and result["artifact"]["read_back_byte_exact"]
        and result["verification"]["success_found_by_meko_id"]
    )
    return result


def _counts(datapack: dict) -> dict:
    return {
        key: datapack.get(key)
        for key in ("memory_count", "knowledge_count",
                    "collective_memory_count", "learnings_count")
    }


def _found_by_meko_id(store, record_id: str) -> bool:
    record = store.get(record_id)
    meko_id = record.metadata.get("meko_memory_id") if record else None
    if not meko_id:
        return False
    # Promoted records resolve through the merged list/search surfaces.
    return any(
        r.metadata.get("meko_memory_id") == meko_id for r in store.list())


def print_report(result: dict) -> None:
    phases = result["phases"]
    print("=" * 72)
    print("HANDOFF LIVE MEKO DEMO — agents on a real Meko datapack")
    print("Synthetic tickets only. Solver simulated and labelled; "
          "memory is live Meko.")
    print("=" * 72)
    print(f"Datapack: {result['datapack_id']}")
    print(f"Run scope: tenant:{result['tenant_scope']}  "
          f"counts {result['datapack_counts_before']} -> "
          f"{result['datapack_counts_after']}")
    print(f"Conversations: {result['conversation_ids']}")
    print(f"\n1. Triage (new ticket): "
          f"{phases['triage_new_ticket']['answer']}")
    solved = phases["resolver_solves_and_remembers"]
    print(f"2. Resolver solved; success {solved['success']}")
    print(f"   failure recorded {solved['failure']}")
    print(f"   state notes (private) {solved['state_notes_private']}")
    reused = phases["fresh_resolver_reuses"]
    print(f"3. Fresh Resolver: {reused['status']}, "
          f"solver calls={reused['solver_calls']}, "
          f"cites={reused['citations']}")
    avoided = phases["fresh_resolver_avoids_failure"]
    print(f"4. Fresh Resolver avoided known failure "
          f"{avoided['avoided_failure_id']}: {avoided['status']}")
    audit = phases["fresh_auditor_explains"]
    print(f"5. Fresh Auditor: gaps_none={audit['gaps_none']}, "
          f"evidence_digest_verified={audit['evidence_digest_verified']}")
    print(f"6. Artifact {result['artifact']['filename']} "
          f"sha256={result['artifact']['content_hash_sha256']} "
          f"read_back_byte_exact="
          f"{result['artifact']['read_back_byte_exact']}")
    print(f"\nVerification: {json.dumps(result['verification'])}")
    print(f"OK: {result['ok']}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Triage/Resolver/Auditor against a live Meko "
                    "datapack (MEKO_API_KEY + MEKO_DATAPACK_ID env).")
    parser.add_argument("--out", help="also write the evidence JSON here")
    parser.add_argument("--run-id", default=None,
                        help="unique run scope suffix (default: timestamp)")
    args = parser.parse_args(argv)
    result = run_live_demo(lambda: MekoMemoryStore(), run_id=args.run_id)
    print_report(result)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        print(f"Wrote {args.out}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
