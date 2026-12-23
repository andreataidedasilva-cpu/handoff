"""Export real prototype runs as data for the visual demo.

Run with:  python3 -m handoff.export_demo

This executes the actual agents, coordination protocol, consolidation
pass and benchmark on synthetic data, and writes the observed events and
metrics to ``demo/data.json`` plus a ``demo/data.js`` wrapper
(``window.HANDOFF_DEMO = ...``) so ``demo/index.html`` works by simply
opening the file, with no server and no network.

Nothing in the visual demo is invented in HTML: every number, memory
count and step shown there comes from this export. Token counts are
estimates (documented estimator) and model calls/time are simulated;
both are labelled as such in the exported data and in the UI.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agents import AuditorAgent, ResolverAgent, TriageAgent
from .benchmark import run_benchmark
from .consolidate import Consolidator, seed_raw_demo
from .context import ContextBudget
from .coordination import CompletionReport, CoordinationManager, Intent
from .demo import (ManualClock, benchmark as demo_benchmark,
                   run_trust_scene, seed_distractors)
from .models import (
    DECISION,
    FACT,
    FAILURE,
    PROMOTABLE_KINDS,
    RAW_NOTE,
    STATE,
    SUCCESS,
    Ticket,
)
from .store import LocalMemoryStore

MEMORY_KINDS = (SUCCESS, STATE, FAILURE, FACT, DECISION)


def memory_snapshot(store: LocalMemoryStore) -> dict:
    """Shared verified memory counts by kind, plus private drafts."""
    counts = {kind: 0 for kind in MEMORY_KINDS}
    for record in store.list():
        if record.kind in counts and record.is_shared_verified:
            # State notes count only while active: a completed note is
            # history, not work in progress.
            if record.kind == STATE and record.metadata.get("status") != "active":
                continue
            counts[record.kind] += 1
    counts["private_drafts"] = len(
        [r for r in store.list(RAW_NOTE) if not r.metadata.get("consolidated_into")
         and r.metadata.get("consolidation_status") != "held"]
    )
    counts["held_drafts"] = len(
        [r for r in store.list(RAW_NOTE)
         if r.metadata.get("consolidation_status") == "held"]
    )
    for status in ("quarantined", "superseded", "expired"):
        counts[status] = len(store.list(status=status))
    counts["total_records"] = len(store.list())
    return counts


def _step(actor: str, action: str, detail: str, status: str = "info") -> dict:
    return {"actor": actor, "action": action, "detail": detail,
            "status": status}


def build_demo_data() -> dict:
    store = LocalMemoryStore()
    clock = ManualClock()
    coordinator = CoordinationManager(store, lock_ttl_seconds=300, clock=clock)
    budget = ContextBudget(store)
    triage = TriageAgent("triage-1", store, coordinator, budget)
    resolver1 = ResolverAgent("resolver-1", store, coordinator, budget)
    resolver2 = ResolverAgent("resolver-2", store, coordinator, budget)
    auditor = AuditorAgent("auditor-1", store, coordinator, budget)
    seed_distractors(store)

    scenes: list[dict] = []

    def add_scene(scene_id, title, caption, steps, metrics=None):
        scenes.append({
            "id": scene_id,
            "title": title,
            "caption": caption,
            "steps": steps,
            "memory": memory_snapshot(store),
            "metrics": metrics or {},
        })

    # Scene 1: solve and remember -------------------------------------------
    ticket1 = Ticket(
        id="T-1001",
        title="SSO login loop after IdP certificate rotation",
        body="Users are redirected in a loop after the identity provider "
             "rotated its signing certificate.",
        resource="tenant:northwind/auth/sso",
        requested_action="Update SAML signing certificate and clear "
                         "metadata cache",
        proposed_approach="update-saml-certificate",
    )
    triage_result = triage.handle(ticket1)
    result1 = resolver1.solve(ticket1)
    add_scene(
        "solve",
        "1 · A new ticket is resolved — and remembered",
        "Triage finds no prior solution. Resolver fixes it under the "
        "coordination protocol and records solution, evidence and "
        "decision trace in shared memory.",
        [
            _step("Triage", "Classifies the ticket",
                  triage_result.answer, "classified"),
            _step("Resolver", "Double pre-read, state note, then solves",
                  result1.answer, "solved"),
            _step("Shared memory", "Success record written",
                  f"Record {result1.record_id} with summary, detail and "
                  "verbatim evidence behind one pointer.", "memory"),
        ],
        {"context_tokens_est": result1.context.total_tokens,
         "simulated_model_calls": result1.simulated_model_calls},
    )

    # Scene 2: reuse by a fresh session --------------------------------------
    ticket2 = Ticket(
        id="T-1002",
        title="SSO redirect loop after certificate change",
        body="Users stuck looping to the login page since the IdP "
             "certificate changed.",
        resource="tenant:northwind/auth/sso",
        requested_action="Restore SSO login",
        proposed_approach="update-saml-certificate",
    )
    fresh = ResolverAgent("resolver-fresh", store, coordinator, budget)
    result2 = fresh.solve(ticket2)
    add_scene(
        "reuse",
        "2 · A fresh session answers from memory",
        "A brand-new Resolver session with no local history reuses the "
        "prior solution. Zero simulated model calls; the context audit "
        "shows what was left out, nothing is truncated silently.",
        [
            _step("Resolver (fresh session)", "Searches shared memory first",
                  result2.answer, "reused"),
            _step("Shared memory", "Prior solution cited",
                  f"Cited {', '.join(result2.citations)}; "
                  f"{len(result2.context.omitted)} memories left out of "
                  "context, each one audited.", "memory"),
        ],
        {"context_tokens_est": result2.context.total_tokens,
         "simulated_model_calls": result2.simulated_model_calls},
    )

    # Scene 3: coordination ---------------------------------------------------
    resource = "tenant:northwind/billing/invoice-template"
    steps = []
    first = coordinator.preflight(Intent(
        agent_id="resolver-1", resource=resource,
        action="Update invoice template footer",
        why="ticket T-2001, legal footer change"))
    steps.append(_step(
        "Resolver", "Writes a specific state note before starting",
        f"Working on {resource}: update invoice template footer "
        "(ticket T-2001, legal footer change).", "working"))
    snapshot_blocked = memory_snapshot(store)
    waiter_overwrite = Intent(
        agent_id="resolver-2", resource=resource,
        action="Replace invoice template with new branding",
        why="ticket T-2002, rebrand", overwrites=True)
    waiter_verify = Intent(
        agent_id="triage-1", resource=resource,
        action="Verify invoice template renders correctly",
        why="ticket T-2003, QA check", overwrites=False)
    blocked_a = coordinator.preflight(waiter_overwrite)
    blocked_b = coordinator.preflight(waiter_verify)
    steps.append(_step(
        "Resolver 2", "Blocked instead of interfering",
        f"Pre-read found resolver-1's state note; attempt recorded, "
        f"executing agent notified. Acquired: {blocked_a.acquired}.",
        "blocked"))
    steps.append(_step(
        "Triage", "Blocked too — same rule for every agent",
        f"No privileged role: Triage also waits. "
        f"Acquired: {blocked_b.acquired}.", "blocked"))
    for notice in coordinator.notices_for("resolver-1"):
        steps.append(_step("Shared memory", "Notice to the executor",
                           notice.summary, "notice"))
    report = CompletionReport(
        agent_id="resolver-1", resource=resource,
        summary="Invoice template footer updated and verified.",
        changed_resources=(resource,))
    coordinator.complete(first.note.id, report)
    steps.append(_step(
        "Resolver", "Completes and reports current state to waiters",
        report.summary, "completed"))
    for intent in (waiter_overwrite, waiter_verify):
        decision, reason = CoordinationManager.decide_after_completion(
            intent, report)
        steps.append(_step(
            intent.agent_id, f"Waiter decides: {decision}", reason,
            "escalated" if decision == "escalate" else "proceed"))
    # Dead-session expiry, same scene family.
    dead = coordinator.preflight(Intent(
        agent_id="resolver-ghost", resource="tenant:northwind/reports/export",
        action="Rebuild report export", why="ticket T-2004"))
    clock.advance(301)
    takeover = coordinator.preflight(Intent(
        agent_id="resolver-2", resource="tenant:northwind/reports/export",
        action="Rebuild report export",
        why="ticket T-2004, taking over after expiry"))
    steps.append(_step(
        "Shared memory", "A dead session's note expires",
        f"Ghost note acquired: {dead.acquired}; after the TTL with no "
        f"heartbeat, resolver-2 acquires: {takeover.acquired}.", "expired"))
    coordinator.complete(takeover.note.id, CompletionReport(
        agent_id="resolver-2", resource="tenant:northwind/reports/export",
        summary="Export rebuilt.",
        changed_resources=("tenant:northwind/reports/export",)))
    add_scene(
        "coordination",
        "3 · Coordination: nobody steps on anybody",
        "State notes are read before executing. Waiters are blocked, "
        "notified and given a completion report; one escalates to the "
        "human, one proceeds. Dead sessions expire instead of blocking "
        "the team forever.",
        steps,
        {"memory_while_blocked": snapshot_blocked},
    )

    # Scene 4: failure learning ----------------------------------------------
    ticket_fail = Ticket(
        id="T-3001", title="Stale session cache after deploy",
        body="Users see stale session data after the latest deploy.",
        resource="tenant:northwind/cache/session-store",
        requested_action="Clear stale session cache",
        proposed_approach="flush-all-sessions")
    result_fail = resolver1.solve(
        ticket_fail, failing_approaches=frozenset({"flush-all-sessions"}))
    ticket_fail2 = Ticket(
        id="T-3002", title="Product catalog cache shows old prices",
        body="Catalog pages show outdated prices after a price update.",
        resource="tenant:northwind/cache/catalog",
        requested_action="Clear stale catalog cache",
        proposed_approach="flush-all-sessions")
    result_fail2 = resolver2.solve(
        ticket_fail2, failing_approaches=frozenset({"flush-all-sessions"}))
    add_scene(
        "failure",
        "4 · Failure memory: never fail the same way twice",
        "The first agent tries a dead end, records it once, and solves "
        "with the correct path. The next agent reads the failure record "
        "before acting and skips the wasted attempt.",
        [
            _step("Resolver", "Tries 'flush-all-sessions' — it fails",
                  f"Failure recorded as {result_fail.avoided_failure_id}, "
                  "then solved with the correct path.", "failure"),
            _step("Resolver 2", "Reads failure memory before acting",
                  f"Known failure avoided "
                  f"({result_fail2.avoided_failure_id}); solved directly "
                  f"with {result_fail2.simulated_model_calls} simulated "
                  "model calls, no wasted attempt.", "avoided"),
        ],
        {"first_simulated_calls": result_fail.simulated_model_calls,
         "next_simulated_calls": result_fail2.simulated_model_calls},
    )

    # Scene 5: auditor ---------------------------------------------------------
    explanation = auditor.explain(result1.record_id)
    add_scene(
        "auditor",
        "5 · Auditor explains from shared memory alone",
        "A fresh Auditor session reconstructs why the decision was "
        "made, follows the pointer to the verbatim evidence, verifies "
        "its digest, and says whether the solution is safe to reuse.",
        [
            _step("Auditor", "Explains the past decision",
                  explanation.answer, "explained"),
        ],
        {"simulated_model_calls": explanation.simulated_model_calls},
    )

    # Scene 6: consolidation + scoped recall ----------------------------------
    raw_notes = seed_raw_demo(store)
    shared_before = len([r for r in store.list()
                         if r.is_shared_verified
                         and r.kind in PROMOTABLE_KINDS])
    drafts_snapshot = memory_snapshot(store)
    report = Consolidator(store).run()
    shared_after = len([r for r in store.list()
                        if r.is_shared_verified
                        and r.kind in PROMOTABLE_KINDS])
    ticket7 = Ticket(
        id="T-4001", title="SSO redirect loop again after certificate change",
        body="Users loop to the login page; IdP certificate changed again.",
        resource="tenant:northwind/auth/sso",
        requested_action="Restore SSO login",
        proposed_approach="update-saml-certificate")
    package7 = budget.build(
        "resolver", query=ticket7.text,
        ticket_text=f"{ticket7.title}. {ticket7.body}",
        scope_project=ticket7.scope_project,
        scope_topic=ticket7.scope_topic)
    leaked = [r.id for r, _ in package7.retrieved + package7.deep_retrieved
              if r.scope_project not in ("", "northwind")]
    promoted = store.get(report.promoted_ids[0]) if report.promoted_ids else None
    add_scene(
        "consolidation",
        "6 · Consolidation: drafts in, clean shared memory out",
        "Private raw drafts — duplicates and an unverified guess "
        "included — are mined, deduplicated and promoted only when "
        "verified. Scoped layered recall then scans a handful of "
        "records, never another client's.",
        [
            _step("Agents", "Leave private raw drafts during the day",
                  f"{len(raw_notes)} drafts, {shared_before} shared "
                  "verified memories before the pass.", "drafts"),
            _step("Consolidation", "Mines, deduplicates, promotes verified",
                  f"Scanned {report.scanned}, groups {report.groups}, "
                  f"promoted {report.promoted}, duplicates merged "
                  f"{report.duplicates_merged}, held unverified "
                  f"{report.held_unverified}. Shared memory "
                  f"{shared_before} → {shared_after}.", "consolidated"),
            _step("Resolver", "Scoped layered recall for a new ticket",
                  f"Scanned {package7.layer('scoped').scanned} candidates "
                  f"out of {len(store.list())} records; cross-client "
                  f"records in context: {len(leaked)}; total context "
                  f"{package7.total_tokens} tokens (est.).", "recall"),
            _step("Shared memory", "Evidence preserved behind the pointer",
                  f"Promoted record {promoted.id if promoted else '-'} "
                  "keeps verbatim evidence; digest verified: "
                  f"{bool(promoted and promoted.evidence_intact())}.",
                  "memory"),
        ],
        {
            "raw_drafts": len(raw_notes),
            "shared_before": shared_before,
            "shared_after": shared_after,
            "promoted": report.promoted,
            "duplicates_merged": report.duplicates_merged,
            "held_unverified": report.held_unverified,
            "drafts_snapshot": drafts_snapshot,
            "scoped_scanned": package7.layer("scoped").scanned,
            "total_records": len(store.list()),
            "cross_client_in_context": len(leaked),
            "layers": [
                {"name": layer.name, "tokens": layer.tokens,
                 "cap_tokens": layer.cap_tokens, "scanned": layer.scanned,
                 "used": layer.used}
                for layer in package7.layers
            ],
            "context_tokens_est": package7.total_tokens,
        },
    )

    # Scene 7: trust governance ------------------------------------------------
    trust_scene = run_trust_scene(store, coordinator, budget, auditor)
    add_scene(
        "trust",
        "7 · Trust: memory that knows when not to trust itself",
        "Shared memory without governance is just a faster shared "
        "mistake. A stale solution is superseded and never reused; "
        "contradictory memories are quarantined until a human picks a "
        "winner; a poisoned low-confidence draft is barred from shared "
        "memory; expired facts leave recall.",
        trust_scene["steps"],
        trust_scene["metrics"],
    )

    # Scene 8: token scenarios + benchmark ------------------------------------
    rows = demo_benchmark(store, budget)
    bench = run_benchmark()
    add_scene(
        "benchmark",
        "8 · The numbers: tokens, reuse, errors, leakage",
        "Same ticket, three context strategies — then a reproducible "
        "96-ticket benchmark with an ablation study: switch one layer "
        "off at a time and measure what it was contributing. A trust "
        "suite injects stale, expired, poisoned and contradictory "
        "memories and measures improper reuse with governance on vs. off.",
        [
            _step("Benchmark", "Context strategies compared",
                  "; ".join(
                      f"{r['scenario']}: {r['context_tokens_est']} tokens "
                      f"(est.), {r['simulated_model_calls']} simulated "
                      f"calls, {r['error_repeats']}/10 error repeats"
                      for r in rows), "metrics"),
        ],
        {"token_scenarios": rows},
    )

    # Scene 9: measured live Meko run (exported evidence, real IDs) -------
    live_path = (Path(__file__).resolve().parent.parent
                 / "benchmark" / "live_meko_results.json")
    if live_path.exists():
        live = json.loads(live_path.read_text(encoding="utf-8"))
        lp = live["phases"]
        solved = lp["resolver_solves_and_remembers"]
        add_scene(
            "live-meko",
            "9 · Live on Meko: same agents, real datapack",
            "Measured run on the handoff-contextcon Meko datapack: "
            "success/failure promoted to shared knowledge, state notes "
            "private, fresh sessions reuse and audit from Meko recall "
            "alone. Real Meko memory IDs below; full evidence in "
            "benchmark/live_meko_results.json.",
            [
                _step("Triage", "New ticket, Meko recall empty",
                      lp["triage_new_ticket"]["answer"], "classified"),
                _step("Resolver", "Solves; success promoted to shared "
                      "knowledge",
                      f"Meko memory {solved['success']['meko_memory_id']} "
                      f"(Handoff {solved['success']['handoff_id']}); "
                      f"failure {solved['failure']['meko_memory_id']} "
                      "also promoted; state note stayed private.",
                      "solved"),
                _step("Resolver (fresh session)",
                      "Reuses from Meko shared knowledge",
                      f"Status {lp['fresh_resolver_reuses']['status']}, "
                      f"solver calls "
                      f"{lp['fresh_resolver_reuses']['solver_calls']}, "
                      f"cites {lp['fresh_resolver_reuses']['citations']}.",
                      "reused"),
                _step("Resolver (fresh session)",
                      "Avoids the recorded failure",
                      "Avoided failure "
                      f"{lp['fresh_resolver_avoids_failure']['avoided_failure_id']} "
                      "recalled from Meko on a different ticket.",
                      "memory"),
                _step("Auditor (fresh session)",
                      "Explains from Meko records alone",
                      f"Gaps none: "
                      f"{lp['fresh_auditor_explains']['gaps_none']}; "
                      "evidence digest verified: "
                      f"{lp['fresh_auditor_explains']['evidence_digest_verified']}; "
                      f"artifact sha256 "
                      f"{live['artifact']['content_hash_sha256'][:16]}… "
                      "read back byte-exact.", "explained"),
            ],
            {"datapack_counts_before": live["datapack_counts_before"],
             "datapack_counts_after": live["datapack_counts_after"],
             "conversations": len(live["conversation_ids"])},
        )

    return {
        "title": "Handoff",
        "tagline": "Agents that remember, coordinate, and never solve it twice.",
        "honesty": (
            "Synthetic data only. Token counts are estimates "
            "(ceil(characters / 4)). Model calls and model time are "
            "simulated; the solver is a deterministic stand-in. Memory "
            "behaviour — scoped search, layered recall, reuse, failure "
            "avoidance, coordination, consolidation, trust governance, "
            "leakage — is "
            "measured through the real code paths. Scenes 1-8 run "
            "offline; scene 9 is exported from a measured live run of "
            "the same agents on a real Meko datapack "
            "(benchmark/live_meko_results.json)."
        ),
        "agents": [
            {"name": "Triage", "role": "Classifies, searches memory first, "
             "reuses prior solutions."},
            {"name": "Resolver", "role": "Solves under the coordination "
             "protocol and records solution, evidence and trace."},
            {"name": "Auditor", "role": "Fresh session; explains decisions "
             "from shared memory alone."},
        ],
        "memory_kinds": list(MEMORY_KINDS),
        "scenes": scenes,
        "benchmark": bench,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export visual demo data")
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent.parent / "demo"),
        help="where to write data.json / data.js",
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    data = build_demo_data()
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    (out / "data.json").write_text(payload + "\n", encoding="utf-8")
    (out / "data.js").write_text(
        "window.HANDOFF_DEMO = " + payload + ";\n", encoding="utf-8")
    print(f"Wrote {out / 'data.json'} and {out / 'data.js'} "
          f"({len(data['scenes'])} scenes, benchmark seed "
          f"{data['benchmark']['seed']}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
