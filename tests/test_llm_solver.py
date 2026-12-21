"""Real-LLM solver path, exercised only with fake transports (no network)."""

import unittest

from handoff.agents import ResolverAgent
from handoff.context import ContextBudget
from handoff.coordination import CoordinationManager
from handoff.llm import DeepSeekSolver, LLMNotConfigured
from handoff.llm_benchmark import MAX_PAIRS, run
from handoff.models import Ticket
from handoff.store import LocalMemoryStore


def fake_transport_factory(calls):
    def transport(url, headers, payload):
        calls.append((url, headers, payload))
        return {
            "model": "deepseek-flash",
            "choices": [{"message": {"content": "Fixed and verified."}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 25,
                      "total_tokens": 325},
        }
    return transport


class RealLLMSolverTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.coordinator = CoordinationManager(self.store)
        self.budget = ContextBudget(self.store)
        self.calls = []
        self.solver = DeepSeekSolver(
            api_key="fake",
            transport=fake_transport_factory(self.calls),
        )

    def ticket(self, tid="T-1"):
        return Ticket(
            id=tid,
            title="SSO login loop after certificate rotation",
            body="Users loop back to login after the IdP certificate changed.",
            resource="tenant:northwind/auth/sso",
            requested_action="Restore SSO login",
            proposed_approach="update-saml-certificate",
        )

    def resolver(self, name):
        return ResolverAgent(name, self.store, self.coordinator,
                             self.budget, solver=self.solver)

    def test_new_ticket_one_real_call_usage_recorded(self):
        result = self.resolver("resolver-1").solve(self.ticket())
        self.assertEqual(result.status, "solved")
        self.assertEqual(result.real_model_calls, 1)
        self.assertEqual(result.simulated_model_calls, 0)
        self.assertEqual(result.model_usage["total_tokens"], 325)
        record = self.store.get(result.record_id)
        self.assertEqual(record.metadata["solver"], "real_llm")
        self.assertEqual(record.metadata["model_usage"]["model"],
                         "deepseek-flash")
        url, headers, payload = self.calls[0]
        self.assertTrue(url.endswith("/chat/completions"))
        self.assertEqual(payload["temperature"], 0)
        self.assertLessEqual(payload["max_tokens"], 300)
        self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_repeat_ticket_reused_with_zero_real_calls(self):
        self.resolver("resolver-1").solve(self.ticket("T-1"))
        repeat = self.resolver("resolver-fresh").solve(self.ticket("T-2"))
        self.assertEqual(repeat.status, "reused")
        self.assertEqual(repeat.real_model_calls, 0)
        self.assertEqual(len(self.calls), 1)  # still only the first call

    def test_missing_key_raises_and_releases_coordination_note(self):
        solver = DeepSeekSolver(api_key="", transport=fake_transport_factory([]))
        # Empty string falls back to env; force the unconfigured state.
        solver.api_key = ""
        resolver = ResolverAgent("resolver-1", self.store, self.coordinator,
                                 self.budget, solver=solver)
        with self.assertRaises(LLMNotConfigured):
            resolver.solve(self.ticket())
        self.assertEqual(self.coordinator.active_notes(), [])

    def test_benchmark_pairs_and_cap(self):
        result = run(3, self.solver)
        self.assertEqual(result["real_model_calls"], 3)
        self.assertEqual(result["repeat_reused"], 3)
        self.assertEqual(result["repeat_zero_calls"], 3)
        self.assertEqual(
            result["api_reported_usage_totals"]["total_tokens"], 3 * 325)
        with self.assertRaises(ValueError):
            run(MAX_PAIRS + 1, self.solver)


if __name__ == "__main__":
    unittest.main()
