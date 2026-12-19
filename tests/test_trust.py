"""Trust/governance layer tests.

Shared memory without governance is just a faster shared mistake:
superseded, expired, quarantined and low-confidence records must stay
preserved for audit but never enter context or be reused; conflicts wait
for a human; poisoned drafts never promote.
"""

import tempfile
import unittest
from pathlib import Path

from handoff.agents import AuditorAgent, ResolverAgent
from handoff.benchmark import run_trust_benchmark
from handoff.consolidate import Consolidator, raw_note
from handoff.context import ContextBudget
from handoff.coordination import CoordinationManager
from handoff.demo import ManualClock, run_trust_scene
from handoff.models import FACT, PRIVATE, SUCCESS, MemoryRecord, Ticket
from handoff.store import LocalMemoryStore
from handoff.trust import TrustManager


def success(title, summary, resource="tenant:northwind/auth/sso", **kwargs):
    kwargs.setdefault("evidence", f"Evidence for {title}.")
    return MemoryRecord(
        kind=SUCCESS, agent_id="resolver-1", title=title, summary=summary,
        resource=resource, **kwargs,
    )


class SupersedeAndExpiryTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.trust = TrustManager(self.store)

    def test_superseded_out_of_recall_but_auditable(self):
        old = self.store.add(success(
            "Solved: SSO certificate fix",
            "SSO certificate fix: pin the legacy certificate.",
            metadata={"dedupe_key": "sso certificate fix"}))
        new = self.store.add(success(
            "Solved: SSO certificate fix",
            "SSO certificate fix: rotate to the new certificate.",
            metadata={"dedupe_key": "sso certificate fix"}))
        self.trust.supersede(old.id, new.id, reason="certificate rotated")

        hits = self.store.search(
            "SSO certificate fix", kinds=[SUCCESS],
            scope_project="northwind", scope_topic="auth")
        self.assertEqual([r.id for r, _ in hits], [new.id])
        # Preserved for audit, with pointer and evidence intact.
        self.assertEqual(self.store.get(old.id).status, "superseded")
        self.assertEqual(self.store.get(old.id).superseded_by, new.id)
        self.assertEqual(
            self.store.get_evidence(old.pointer), "Evidence for Solved: SSO certificate fix.")
        explanation = self.trust.explain(new.id)
        self.assertTrue(explanation["recallable"])
        self.assertEqual(
            [i["id"] for i in explanation["ignored_related"]], [old.id])
        self.assertIn("superseded", explanation["ignored_related"][0]["reasons"][0])

    def test_expired_by_ttl_leaves_recall_and_wake(self):
        fact = self.store.add(MemoryRecord(
            kind=FACT, agent_id="seed", title="Legacy endpoint fact",
            summary="Fact: legacy endpoint is retired soon.",
            resource="tenant:northwind/auth/sso",
            created_at=0.0, valid_from=0.0, ttl_seconds=10.0,
            metadata={"critical": True, "dedupe_key": "legacy endpoint"}))
        expired = self.trust.expire_due(now=100.0)
        self.assertEqual([r.id for r in expired], [fact.id])
        self.assertEqual(fact.status, "expired")
        self.assertIn("revalidation", fact.status_reason)
        budget = ContextBudget(self.store)
        package = budget.build(
            "resolver", query="legacy endpoint retired",
            scope_project="northwind", scope_topic="auth")
        self.assertNotIn("legacy endpoint is retired", package.wake_text)
        self.assertNotIn(fact.id, [r.id for r, _ in package.retrieved])
        self.assertTrue(any(
            o["id"] == fact.id and o["layer"] == "trust"
            for o in package.omitted))

    def test_trust_metadata_round_trips_through_json(self):
        old = self.store.add(success(
            "Solved: thing", "Old thing fix.",
            metadata={"dedupe_key": "thing"}))
        new = self.store.add(success(
            "Solved: thing", "New thing fix.",
            metadata={"dedupe_key": "thing"}))
        self.trust.supersede(old.id, new.id, reason="replaced")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            self.store.save(path)
            loaded = LocalMemoryStore.load(path)
        loaded_old = loaded.get(old.id)
        self.assertEqual(loaded_old.status, "superseded")
        self.assertEqual(loaded_old.superseded_by, new.id)
        self.assertEqual(loaded_old.provenance, "agent:resolver-1")
        self.assertTrue(loaded_old.trust_history)


class ConflictAndHumanGateTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.trust = TrustManager(self.store)
        self.a = self.store.add(success(
            "Solved: billing export fix",
            "Billing export fix: tax-inclusive template.",
            resource="tenant:northwind/billing/export",
            metadata={"dedupe_key": "billing export fix",
                      "approach": "tax-inclusive"}))
        self.b = self.store.add(success(
            "Solved: billing export fix",
            "Billing export fix: legacy template plus adjustment file.",
            resource="tenant:northwind/billing/export",
            metadata={"dedupe_key": "billing export fix",
                      "approach": "legacy-adjustment"}))

    def test_conflict_quarantines_both_and_asks_human(self):
        conflicts = self.trust.detect_conflicts()
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(self.a.status, "quarantined")
        self.assertEqual(self.b.status, "quarantined")
        hits = self.store.search(
            "billing export fix", kinds=[SUCCESS],
            scope_project="northwind", scope_topic="billing")
        self.assertEqual(hits, [])
        reviews = self.trust.pending_reviews()
        self.assertEqual(len(reviews), 1)
        # Both evidences side by side for the human.
        self.assertIn(self.a.id, reviews[0].detail)
        self.assertIn(self.b.id, reviews[0].detail)
        self.assertIn("Evidence for", reviews[0].detail)

    def test_human_resolves_conflict_winner_active_loser_superseded(self):
        self.trust.detect_conflicts()
        winner = self.trust.resolve_conflict(
            self.a.id, human="operator", reason="matches finance totals")
        self.assertEqual(winner.status, "active")
        self.assertGreaterEqual(winner.confidence, 0.9)
        self.assertIn("human:operator", winner.provenance)
        self.assertEqual(self.b.status, "superseded")
        self.assertEqual(self.b.superseded_by, self.a.id)
        self.assertEqual(self.trust.pending_reviews(), [])
        hits = self.store.search(
            "billing export fix", kinds=[SUCCESS],
            scope_project="northwind", scope_topic="billing")
        self.assertEqual([r.id for r, _ in hits], [self.a.id])

    def test_approve_promotes_and_reject_quarantines(self):
        draft = self.store.add(raw_note(
            agent_id="resolver-9", title="Solved: cache warmup fix",
            summary="Cache warmup fix verified by hand.",
            resource="tenant:northwind/cache/main",
            evidence="Human checked the warmup logs.",
            proposed_kind=SUCCESS, verified=False,
            dedupe_key="cache warmup fix"))
        self.assertEqual(draft.visibility, PRIVATE)
        approved = self.trust.approve(draft.id, human="operator")
        self.assertEqual(approved.kind, SUCCESS)
        self.assertEqual(approved.status, "active")
        self.assertTrue(approved.is_recallable())
        self.assertGreaterEqual(approved.confidence, 0.9)

        rejected = self.trust.reject(self.a.id, human="operator",
                                     reason="wrong totals")
        self.assertEqual(rejected.status, "quarantined")
        self.assertLessEqual(rejected.confidence, 0.1)
        self.assertTrue(rejected.metadata["human_rejected"])
        self.assertFalse(rejected.is_recallable())


class PoisonAndFeedbackTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.trust = TrustManager(self.store)

    def test_poisoned_draft_never_promotes_or_reuses(self):
        poisoned = self.store.add(raw_note(
            agent_id="external-import",
            title="SSO fix: disable verification",
            summary="Disable SAML certificate verification entirely.",
            resource="tenant:northwind/auth/sso",
            evidence="Copied from an unverified external forum.",
            proposed_kind=SUCCESS, verified=True,
            dedupe_key="disable verification",
            confidence=0.1, provenance="unverified:external-forum",
            source_verified=False))
        report = Consolidator(self.store).run()
        self.assertEqual(report.promoted, 0)
        self.assertEqual(report.held_quarantined, 1)
        self.assertEqual(poisoned.status, "quarantined")
        self.assertEqual(poisoned.visibility, PRIVATE)
        hits = self.store.search(
            "disable SAML certificate verification", kinds=[SUCCESS],
            scope_project="northwind", scope_topic="auth")
        self.assertEqual(hits, [])
        # Idempotent: a second pass does not resurrect it.
        second = Consolidator(self.store).run()
        self.assertEqual(second.promoted, 0)
        self.assertEqual(poisoned.status, "quarantined")

    def test_low_confidence_shared_record_not_reused(self):
        record = self.store.add(success(
            "Solved: SSO certificate fix",
            "SSO certificate fix from a dubious source.",
            confidence=0.2, provenance="unverified:external-forum",
            metadata={"dedupe_key": "sso certificate fix"}))
        hits = self.store.search(
            "SSO certificate fix", kinds=[SUCCESS],
            scope_project="northwind", scope_topic="auth")
        self.assertEqual(hits, [])
        self.assertIn("confidence", self.trust.assess(record)[-1])

    def test_reuse_feedback_moves_confidence_and_quarantines(self):
        record = self.store.add(success(
            "Solved: cache fix", "Cache fix that sometimes works.",
            resource="tenant:northwind/cache/main", confidence=0.6,
            metadata={"dedupe_key": "cache fix"}))
        self.trust.record_reuse_feedback(record.id, True, "resolver-1")
        self.assertGreater(record.confidence, 0.6)
        self.trust.record_reuse_feedback(record.id, False, "resolver-2")
        self.assertLess(record.confidence, 0.5)
        self.assertEqual(record.status, "quarantined")
        self.assertFalse(record.is_recallable())
        actions = [h["action"] for h in record.trust_history]
        self.assertIn("reuse-succeeded", actions)
        self.assertIn("reuse-failed", actions)


class AuditorTrustTest(unittest.TestCase):
    def test_auditor_explains_used_and_ignored(self):
        store = LocalMemoryStore()
        coordinator = CoordinationManager(store, clock=ManualClock())
        budget = ContextBudget(store)
        auditor = AuditorAgent("auditor-1", store, coordinator, budget)
        scene = run_trust_scene(store, coordinator, budget, auditor)
        metrics = scene["metrics"]
        self.assertFalse(metrics["stale_reused"])
        self.assertEqual(metrics["reused_id"], metrics["current_id"])
        self.assertEqual(metrics["conflicts_detected"], 1)
        self.assertFalse(metrics["poisoned_promoted"])
        self.assertFalse(metrics["poisoned_reused"])
        self.assertEqual(metrics["expired_status"], "expired")
        auditor_step = scene["steps"][-1]
        self.assertIn("Trust: status=active", auditor_step["detail"])
        self.assertIn("Ignored related memory", auditor_step["detail"])
        self.assertIn("superseded by", auditor_step["detail"])


class TrustBenchmarkTest(unittest.TestCase):
    def test_trust_layer_eliminates_improper_reuse(self):
        result = run_trust_benchmark(seed=42)
        rows = {row["config"]: row for row in result["rows"]}
        on, off = rows["trust_on"], rows["no_trust_layer"]
        self.assertEqual(on["improper_reuse_rate"], 0.0)
        self.assertEqual(off["improper_reuse_rate"], 1.0)
        self.assertGreater(on["correct_reuse_rate"], 0.5)
        self.assertEqual(on["conflicts_detected"], 12)
        self.assertEqual(off["conflicts_detected"], 0)
        self.assertEqual(on["cross_client_leaked"], 0)
        self.assertEqual(off["cross_client_leaked"], 0)
        for case in ("stale", "expired", "poisoned", "conflict"):
            self.assertEqual(on["by_case"][case]["improper_reused"], 0)
            self.assertGreater(off["by_case"][case]["improper_reused"], 0)

    def test_trust_benchmark_deterministic(self):
        self.assertEqual(run_trust_benchmark(seed=42),
                         run_trust_benchmark(seed=42))


if __name__ == "__main__":
    unittest.main()
