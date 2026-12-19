import unittest

from handoff.coordination import (
    CompletionReport,
    CoordinationManager,
    Intent,
    resources_overlap,
)
from handoff.demo import ManualClock
from handoff.store import LocalMemoryStore


class CoordinationProtocolTest(unittest.TestCase):
    def setUp(self):
        self.store = LocalMemoryStore()
        self.clock = ManualClock()
        self.coordinator = CoordinationManager(
            self.store, lock_ttl_seconds=300, clock=self.clock
        )
        self.resource = "tenant:acme/billing/invoice-template"

    def intent(self, agent, overwrites=False, resource=None):
        return Intent(
            agent_id=agent,
            resource=resource or self.resource,
            action="change the template",
            why="ticket",
            overwrites=overwrites,
        )

    def test_resource_overlap(self):
        self.assertTrue(resources_overlap("a/b", "a/b/c"))
        self.assertTrue(resources_overlap("a/b/c", "a/b"))
        self.assertFalse(resources_overlap("a/b", "a/c"))
        self.assertFalse(resources_overlap("", "a/b"))

    def test_second_agent_is_blocked_and_first_is_notified(self):
        first = self.coordinator.preflight(self.intent("agent-1"))
        self.assertTrue(first.acquired)
        second = self.coordinator.preflight(self.intent("agent-2"))
        self.assertFalse(second.acquired)
        self.assertEqual(second.blocked_by.agent_id, "agent-1")
        notices = self.coordinator.notices_for("agent-1")
        self.assertEqual(len(notices), 1)
        self.assertIn("agent-2", notices[0].summary)

    def test_completion_notifies_waiters_and_decisions_split(self):
        first = self.coordinator.preflight(self.intent("agent-1"))
        overwrite = self.intent("agent-2", overwrites=True)
        verify = self.intent("agent-3", overwrites=False)
        self.coordinator.preflight(overwrite)
        self.coordinator.preflight(verify)
        report = CompletionReport(
            agent_id="agent-1",
            resource=self.resource,
            summary="Footer updated.",
            changed_resources=(self.resource,),
        )
        self.coordinator.complete(first.note.id, report)
        self.assertTrue(self.coordinator.notices_for("agent-2"))
        self.assertTrue(self.coordinator.notices_for("agent-3"))
        self.assertEqual(
            CoordinationManager.decide_after_completion(overwrite, report)[0],
            "escalate",
        )
        self.assertEqual(
            CoordinationManager.decide_after_completion(verify, report)[0],
            "proceed",
        )
        # After completion the resource is free again.
        self.assertTrue(self.coordinator.preflight(verify).acquired)

    def test_expired_note_no_longer_blocks(self):
        self.coordinator.preflight(self.intent("agent-ghost"))
        self.clock.advance(301)
        self.assertTrue(self.coordinator.preflight(self.intent("agent-2")).acquired)

    def test_heartbeat_keeps_note_alive(self):
        first = self.coordinator.preflight(self.intent("agent-1"))
        self.clock.advance(200)
        self.coordinator.heartbeat(first.note.id)
        self.clock.advance(200)  # 400s total, but heartbeat extended the TTL
        self.assertFalse(self.coordinator.preflight(self.intent("agent-2")).acquired)

    def test_unrelated_resource_is_not_blocked(self):
        self.coordinator.preflight(self.intent("agent-1"))
        other = self.intent("agent-2", resource="tenant:acme/auth/sso")
        self.assertTrue(self.coordinator.preflight(other).acquired)


if __name__ == "__main__":
    unittest.main()
