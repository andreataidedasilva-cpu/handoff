import unittest

from handoff.agents import AuditorAgent, ResolverAgent, TriageAgent
from handoff.context import ContextBudget
from handoff.coordination import CoordinationManager
from handoff.demo import ManualClock, seed_distractors
from handoff.models import FAILURE, Ticket
from handoff.store import LocalMemoryStore


def sso_ticket(ticket_id="T-1", title="SSO login loop after IdP certificate rotation"):
    return Ticket(
        id=ticket_id,
        title=title,
        body="Users loop back to login after the IdP certificate rotated.",
        resource="tenant:northwind/auth/sso",
        requested_action="Update SAML signing certificate",
        proposed_approach="update-saml-certificate",
    )


class AgentMemoryTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.coordinator = CoordinationManager(self.store, clock=ManualClock())
        self.budget = ContextBudget(self.store)
        seed_distractors(self.store)

    def resolver(self, name="resolver-1"):
        return ResolverAgent(name, self.store, self.coordinator, self.budget)

    def test_success_memory_reuse_by_fresh_agent(self):
        first = self.resolver().solve(sso_ticket())
        self.assertEqual(first.status, "solved")
        variant = sso_ticket("T-2", "SSO redirect loop after certificate change")
        second = self.resolver("resolver-fresh").solve(variant)
        self.assertEqual(second.status, "reused")
        self.assertEqual(second.simulated_model_calls, 0)
        self.assertEqual(second.citations, [first.record_id])

    def test_triage_classifies_and_reuses(self):
        triage = TriageAgent("triage-1", self.store, self.coordinator, self.budget)
        self.assertEqual(triage.handle(sso_ticket()).status, "classified")
        self.resolver().solve(sso_ticket())
        reused = triage.handle(
            sso_ticket("T-2", "SSO redirect loop after certificate change")
        )
        self.assertEqual(reused.status, "reused")

    def test_failure_is_recorded_once_and_then_avoided(self):
        failing = frozenset({"flush-all-sessions"})
        ticket1 = Ticket(
            id="T-3",
            title="Stale session cache after deploy",
            body="Users see stale session data.",
            resource="tenant:northwind/cache/session-store",
            requested_action="Clear stale session cache",
            proposed_approach="flush-all-sessions",
        )
        first = self.resolver().solve(ticket1, failing_approaches=failing)
        self.assertEqual(first.status, "solved")
        self.assertEqual(len(self.store.list(FAILURE)), 13)  # 12 seeded + 1 new
        self.assertIsNotNone(first.avoided_failure_id)

        ticket2 = Ticket(
            id="T-4",
            title="Product catalog cache shows old prices",
            body="Catalog pages show outdated prices.",
            resource="tenant:northwind/cache/catalog",
            requested_action="Clear stale catalog cache",
            proposed_approach="flush-all-sessions",
        )
        second = self.resolver("resolver-2").solve(
            ticket2, failing_approaches=failing
        )
        self.assertEqual(second.status, "solved")
        self.assertEqual(second.avoided_failure_id, first.avoided_failure_id)
        # No second failure record: the known dead end was not repeated.
        self.assertEqual(len(self.store.list(FAILURE)), 13)
        self.assertLess(
            second.simulated_model_calls, first.simulated_model_calls
        )

    def test_blocked_resolver_does_not_interfere(self):
        from handoff.coordination import Intent

        self.coordinator.preflight(
            Intent(
                agent_id="resolver-1",
                resource="tenant:northwind/auth/sso",
                action="Rotate certificate",
                why="ticket T-0",
            )
        )
        result = self.resolver("resolver-2").solve(sso_ticket())
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.simulated_model_calls, 0)

    def test_auditor_explains_from_shared_memory_alone(self):
        solved = self.resolver().solve(sso_ticket())
        auditor = AuditorAgent("auditor-1", self.store, self.coordinator, self.budget)
        explanation = auditor.explain(solved.record_id)
        self.assertIn("Reusable: yes", explanation.answer)
        self.assertIn("Gaps: none found", explanation.answer)
        missing = auditor.explain("mem-9999")
        self.assertIn("Cannot explain", missing.answer)


if __name__ == "__main__":
    unittest.main()
