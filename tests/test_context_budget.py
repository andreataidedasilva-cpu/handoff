import unittest

from handoff.context import ROLE_BUDGETS, ContextBudget, estimate_tokens
from handoff.demo import benchmark, seed_distractors
from handoff.models import CONTEXT_AUDIT
from handoff.store import LocalMemoryStore


class ContextBudgetTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        seed_distractors(self.store)
        self.budget = ContextBudget(self.store)

    def test_token_estimator_is_documented_approximation(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertEqual(estimate_tokens("a" * 401), 101)

    def test_role_minimum_context(self):
        self.assertLess(
            ROLE_BUDGETS["triage"].core_cap_tokens,
            ROLE_BUDGETS["resolver"].core_cap_tokens,
        )
        self.assertLess(
            ROLE_BUDGETS["auditor"].core_cap_tokens,
            ROLE_BUDGETS["resolver"].core_cap_tokens,
        )
        self.assertTrue(
            1500 <= ROLE_BUDGETS["resolver"].core_cap_tokens <= 2500
        )

    def test_caps_topk_and_audit_trail(self):
        package = self.budget.build(
            "triage",
            query="invoice billing payment refund charge dashboard slow cache",
            ticket_text="Ticket: billing problem.",
        )
        budget = ROLE_BUDGETS["triage"]
        self.assertLessEqual(package.core_tokens, budget.core_cap_tokens)
        self.assertLessEqual(package.retrieval_tokens, budget.retrieval_cap_tokens)
        self.assertLessEqual(len(package.retrieved), budget.top_k)
        # Nothing left out silently: omissions are listed with reasons and
        # the package itself is audited in shared memory.
        self.assertTrue(package.omitted)
        self.assertTrue(all("reason" in item for item in package.omitted))
        audits = self.store.list(CONTEXT_AUDIT)
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0].metadata["total_tokens"], package.total_tokens)

    def test_core_truncation_is_never_silent(self):
        package = self.budget.build(
            "triage",
            query="invoice",
            ticket_text="x" * 20000,
        )
        self.assertTrue(package.truncated)
        self.assertLessEqual(
            package.core_tokens, ROLE_BUDGETS["triage"].core_cap_tokens
        )
        self.assertTrue(
            any(item["id"] == "fixed-core" for item in package.omitted)
        )

    def test_benchmark_budgeted_beats_full_dump(self):
        rows = {row["scenario"]: row for row in benchmark(self.store, self.budget)}
        self.assertLess(
            rows["Budgeted (Handoff)"]["context_tokens_est"],
            rows["Full dump"]["context_tokens_est"] // 10,
        )
        self.assertEqual(rows["No memory"]["error_repeat_rate"], 1.0)
        self.assertEqual(rows["Budgeted (Handoff)"]["error_repeat_rate"], 0.0)


if __name__ == "__main__":
    unittest.main()
