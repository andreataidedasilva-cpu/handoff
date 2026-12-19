import tempfile
import unittest
from pathlib import Path

from handoff.agents import AuditorAgent, ResolverAgent
from handoff.consolidate import Consolidator, raw_note, seed_raw_demo
from handoff.context import ROLE_BUDGETS, ContextBudget
from handoff.coordination import CoordinationManager
from handoff.demo import ManualClock, seed_distractors
from handoff.models import FACT, PRIVATE, RAW_NOTE, SUCCESS, MemoryRecord, Ticket
from handoff.store import LocalMemoryStore


def shared(kind, title, resource, summary=None, **kwargs):
    return MemoryRecord(
        kind=kind,
        agent_id="seed",
        title=title,
        summary=summary or title,
        resource=resource,
        **kwargs,
    )


class ScopedSearchTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        seed_distractors(self.store)
        self.store.add(
            shared(
                SUCCESS,
                "SSO loop certificate fix northwind",
                "tenant:northwind/auth/sso",
            )
        )
        self.store.add(
            shared(
                SUCCESS,
                "SSO loop certificate fix globex",
                "tenant:globex/auth/sso",
            )
        )
        self.store.add(
            shared(
                SUCCESS,
                "SSO loop billing workaround northwind",
                "tenant:northwind/billing/invoice",
            )
        )

    def test_scope_filters_before_relevance_no_leak(self):
        hits = self.store.search(
            "SSO loop certificate fix",
            kinds=[SUCCESS],
            scope_project="northwind",
            scope_topic="auth",
        )
        self.assertTrue(hits)
        for record, _score in hits:
            self.assertEqual(record.scope_project, "northwind")
            self.assertEqual(record.scope_topic, "auth")
        # The index bucket was scored, not the whole memory.
        self.assertLess(self.store.last_search_scanned, len(self.store.list()))

    def test_private_unverified_never_returned(self):
        self.store.add(
            raw_note(
                agent_id="resolver-1",
                title="SSO loop secret guess",
                summary="SSO loop certificate guess, unchecked.",
                resource="tenant:northwind/auth/sso",
                evidence="hunch",
                proposed_kind=SUCCESS,
                verified=False,
            )
        )
        hits = self.store.search(
            "SSO loop certificate guess",
            kinds=[SUCCESS, RAW_NOTE],
            scope_project="northwind",
            scope_topic="auth",
        )
        self.assertTrue(all(r.is_shared_verified for r, _ in hits))
        self.assertTrue(all(r.kind != RAW_NOTE for r, _ in hits))


class ConsolidationTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.notes = seed_raw_demo(self.store)

    def test_dedupes_and_promotes_only_verified(self):
        report = Consolidator(self.store).run()
        self.assertEqual(report.scanned, 7)
        self.assertEqual(report.groups, 6)
        self.assertEqual(report.promoted, 5)
        self.assertEqual(report.duplicates_merged, 1)
        self.assertEqual(report.held_unverified, 1)

        # The unverified guess stayed private and out of shared search.
        guess = [n for n in self.notes if "DNS" in n.title][0]
        self.assertEqual(guess.visibility, PRIVATE)
        self.assertEqual(guess.metadata["consolidation_status"], "held")
        hits = self.store.search(
            "SSO loop DNS guess",
            kinds=[SUCCESS],
            scope_project="northwind",
            scope_topic="auth",
        )
        self.assertNotIn(guess.id, [r.id for r, _ in hits])

        # Duplicates merged into one shared record per scope: northwind and
        # globex each keep their own, because scope is part of identity.
        promoted_success = [
            r
            for r in self.store.list(SUCCESS)
            if r.metadata.get("consolidated_from")
        ]
        self.assertEqual(
            sorted(r.scope_project for r in promoted_success),
            ["globex", "northwind"],
        )
        northwind = [r for r in promoted_success if r.scope_project == "northwind"][0]
        self.assertEqual(len(northwind.source_ids), 2)

    def test_consolidation_is_idempotent(self):
        Consolidator(self.store).run()
        second = Consolidator(self.store).run()
        self.assertEqual(second.scanned, 0)
        self.assertEqual(second.promoted, 0)

    def test_merges_into_existing_shared_memory(self):
        Consolidator(self.store).run()
        self.store.add(
            raw_note(
                agent_id="resolver-9",
                title="SSO loop fixed by certificate update (third time)",
                summary="SSO loop fix confirmed again: certificate update.",
                resource="tenant:northwind/auth/sso",
                evidence="Customer: loop again. Agent: certificate fix worked.",
                proposed_kind=SUCCESS,
                verified=True,
                dedupe_key="sso loop certificate fix",
            )
        )
        before = len(self.store.list(SUCCESS))
        report = Consolidator(self.store).run()
        self.assertEqual(report.promoted, 0)
        self.assertEqual(report.merged_into_existing, 1)
        self.assertEqual(len(self.store.list(SUCCESS)), before)


class EvidenceTest(unittest.TestCase):
    def test_evidence_preserved_verbatim_through_consolidation(self):
        store = LocalMemoryStore()
        notes = seed_raw_demo(store)
        primary = notes[0]
        original_evidence = primary.evidence
        report = Consolidator(store).run()
        promoted = [
            store.get(pid)
            for pid in report.promoted_ids
            if store.get(pid).scope_project == "northwind"
            and store.get(pid).kind == SUCCESS
        ][0]
        # Reachable through the pointer, byte for byte, digest verified.
        self.assertEqual(store.get_evidence(promoted.pointer), original_evidence)
        self.assertTrue(promoted.evidence_intact())
        # Source drafts keep their own evidence too; nothing was rewritten.
        self.assertEqual(primary.evidence, original_evidence)

    def test_auditor_reads_evidence_and_detects_tampering(self):
        store = LocalMemoryStore()
        coordinator = CoordinationManager(store, clock=ManualClock())
        budget = ContextBudget(store)
        resolver = ResolverAgent("resolver-1", store, coordinator, budget)
        ticket = Ticket(
            id="T-1",
            title="SSO login loop after IdP certificate rotation",
            body="Users loop back to login after the IdP certificate rotated.",
            resource="tenant:northwind/auth/sso",
            requested_action="Update SAML signing certificate",
            proposed_approach="update-saml-certificate",
        )
        solved = resolver.solve(ticket)
        auditor = AuditorAgent("auditor-1", store, coordinator, budget)
        explanation = auditor.explain(solved.record_id)
        self.assertIn("verbatim, digest verified", explanation.answer)
        self.assertIn("Customer: Users loop back to login", explanation.answer)
        self.assertIn("Reusable: yes", explanation.answer)

        record = store.get(solved.record_id)
        record.evidence = record.evidence + " (edited later)"
        tampered = auditor.explain(solved.record_id)
        self.assertIn("digest mismatch", tampered.answer)
        self.assertIn("Reusable: no", tampered.answer)


class LayeredRecallTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        seed_distractors(self.store)
        seed_raw_demo(self.store)
        Consolidator(self.store).run()
        self.budget = ContextBudget(self.store)

    def test_layers_respect_caps_and_wake_is_tiny(self):
        package = self.budget.build(
            "resolver",
            query="SSO redirect loop certificate login",
            ticket_text="Ticket: SSO loop again.",
            scope_project="northwind",
            scope_topic="auth",
        )
        budget = ROLE_BUDGETS["resolver"]
        self.assertLessEqual(package.wake_tokens, budget.wake_cap_tokens)
        self.assertLessEqual(package.core_tokens, budget.core_cap_tokens)
        self.assertLessEqual(package.retrieval_tokens, budget.retrieval_cap_tokens)
        self.assertLessEqual(package.deep_tokens, budget.deep_cap_tokens)
        for layer in package.layers:
            self.assertLessEqual(layer.tokens, layer.cap_tokens, layer.name)
        # Critical fact wakes with the agent; scoped hit means no deep dive.
        self.assertIn("90 days", package.wake_text)
        self.assertFalse(package.layer("deep").used)
        self.assertEqual(package.deep_retrieved, [])
        # No other client's memory in any layer.
        for record, _ in package.retrieved + package.deep_retrieved:
            self.assertEqual(record.scope_project, "northwind")
        # Audit trail records the layers.
        audit = self.store.list("context_audit")[-1]
        self.assertEqual(
            [layer["name"] for layer in audit.metadata["layers"]],
            ["wake", "core", "scoped", "deep"],
        )

    def test_deep_recall_only_when_needed_and_never_cross_client(self):
        # A cache question asked in the auth scope: scoped recall is weak,
        # so deep recall looks across northwind topics (cache failure),
        # but still never into globex.
        package = self.budget.build(
            "resolver",
            query="flush all sessions cache failed targeted clear",
            ticket_text="Ticket: cache problem.",
            scope_project="northwind",
            scope_topic="auth",
        )
        self.assertTrue(package.layer("deep").used)
        self.assertTrue(package.deep_retrieved)
        for record, _ in package.deep_retrieved:
            self.assertEqual(record.scope_project, "northwind")
            self.assertNotEqual(record.scope_topic, "auth")
        self.assertLessEqual(
            package.deep_tokens, ROLE_BUDGETS["resolver"].deep_cap_tokens
        )


class PersistenceTest(unittest.TestCase):
    def test_scope_evidence_and_visibility_round_trip(self):
        store = LocalMemoryStore()
        seed_raw_demo(store)
        Consolidator(store).run()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            store.save(path)
            loaded = LocalMemoryStore.load(path)
        self.assertEqual(len(loaded.list()), len(store.list()))
        facts = [r for r in loaded.list(FACT) if r.is_shared_verified]
        self.assertTrue(facts)
        self.assertEqual(facts[0].scope, ("northwind", "auth"))
        self.assertTrue(facts[0].evidence_intact())
        private = loaded.list(RAW_NOTE, visibility=PRIVATE)
        self.assertEqual(len(private), 7)

    def test_new_records_never_overwrite_loaded_ones(self):
        # Regression: the id counter restarts per process, so consolidating
        # a loaded store must not reuse loaded ids and clobber records.
        store = LocalMemoryStore()
        seed_raw_demo(store)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory.json"
            store.save(path)
            loaded = LocalMemoryStore.load(path)
            report = Consolidator(loaded).run()
        self.assertEqual(report.promoted, 5)
        self.assertEqual(len(loaded.list()), 12)  # 7 raw + 5 promoted


if __name__ == "__main__":
    unittest.main()
