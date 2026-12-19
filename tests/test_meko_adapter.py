"""Live Meko adapter tests with a fake transport (no network)."""

import json
import os
import unittest
from unittest import mock

from handoff.meko import (
    MekoMemoryStore,
    MekoNotConnected,
    parse_record_text,
    record_metadata,
    serialize_record,
)
from handoff.models import MemoryRecord


def make_record(**overrides):
    fields = dict(
        kind="success",
        agent_id="resolver",
        title="SSO loop fixed",
        summary="Rotated the SAML signing certificate.",
        detail="Root cause: expired certificate.",
        resource="tenant:northwind/auth/sso",
        tags=("sso",),
        evidence="synthetic ticket text",
        metadata={"synthetic": True},
    )
    fields.update(overrides)
    return MemoryRecord(**fields)


class FakeTransport:
    """Routes REST + MCP calls to canned replies, recording every request."""

    def __init__(self):
        self.requests = []
        self.memories = []  # private rows: {id, data}
        self.promoted = []

    def __call__(self, method, url, headers, body):
        payload = json.loads(body) if body else None
        self.requests.append((method, url, headers, payload))
        if url.endswith("/health"):
            return self._json(200, {"data": {"status": "ok"}})
        if url.endswith("/promote-memories"):
            ids = payload["memory_ids"]
            self.promoted.extend(
                row for row in self.memories if row["id"] in ids
            )
            self.memories = [r for r in self.memories if r["id"] not in ids]
            return self._json(200, {"data": {"inserted_ids": ids,
                                              "updated_ids": [],
                                              "not_found_ids": []}})
        if "/artifacts" in url and method == "POST":
            return self._json(201, {"data": {"artifact_id": "a1",
                                              "content_hash": "ab" * 32,
                                              "filename": payload["filename"],
                                              "size_bytes": 3,
                                              "stored_in": "db"}})
        if "/mcp" in url:
            return self._mcp(payload)
        return self._json(404, {"data": None,
                                "error": {"code": "NOT_FOUND",
                                          "message": "nope"}})

    @staticmethod
    def _json(status, obj, headers=None):
        return status, headers or {}, json.dumps(obj).encode()

    def _mcp(self, payload):
        method = payload["method"]
        if method == "initialize":
            return self._json(
                200,
                {"jsonrpc": "2.0", "id": payload["id"],
                 "result": {"protocolVersion": "2025-03-26"}},
                {"Mcp-Session-Id": "sess-1"},
            )
        if method == "notifications/initialized":
            return 202, {}, b""
        params = payload["params"]
        tool, args = params["name"], params["arguments"]
        if tool == "conversation_create":
            result = {"id": "conv-1", "agent_id": args["agent_id"]}
        elif tool == "memory_add":
            row = {"id": "11111111-2222-3333-4444-555555555555",
                   "data": args["text"]}
            self.memories.append(row)
            result = {"results": [{"id": row["id"], "memory": args["text"],
                                   "event": "ADD"}]}
        elif tool == "memory_get_all":
            rows = self.promoted if args.get("promoted") else self.memories
            key = "promoted_memories" if args.get("promoted") else "memories"
            result = {key: rows}
        elif tool == "memory_search":
            result = {"results": [
                {"id": r["id"], "memory": r["data"]} for r in self.memories
            ]}
        elif tool == "knowledgebase_search":
            result = {"results": [
                {"chunk_text": r["data"],
                 "metadata_filters": {"memory_id": r["id"]}}
                for r in self.promoted
            ]}
        else:  # pragma: no cover - guard against adapter drift
            raise AssertionError(f"unexpected tool {tool}")
        body = {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"content": [{"type": "text",
                                        "text": json.dumps(result)}],
                           "isError": False}}
        return self._json(200, body)


class SerializationTests(unittest.TestCase):
    def test_round_trip_preserves_record(self):
        record = make_record()
        parsed = parse_record_text(serialize_record(record))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.id, record.id)
        self.assertEqual(parsed.kind, "success")
        self.assertEqual(parsed.scope, ("northwind", "auth"))
        self.assertEqual(parsed.evidence, "synthetic ticket text")
        self.assertTrue(parsed.evidence_intact())
        self.assertEqual(parsed.tags, ("sso",))

    def test_foreign_memory_is_skipped_not_guessed(self):
        self.assertIsNone(parse_record_text("a plain memory, no marker"))
        self.assertIsNone(parse_record_text("HANDOFF_RECORD_JSON:{broken"))

    def test_metadata_carries_kind_and_scope(self):
        meta = record_metadata(make_record())
        self.assertEqual(meta["handoff_kind"], "success")
        self.assertEqual(meta["scope_project"], "northwind")
        self.assertTrue(meta["synthetic"])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        env = {"MEKO_API_KEY": "test-key-not-real"}
        with mock.patch.dict(os.environ, env):
            self.store = MekoMemoryStore(
                datapack_id="dp-1", transport=self.transport
            )

    def test_missing_key_raises_not_connected(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            store = MekoMemoryStore(datapack_id="dp-1",
                                    transport=self.transport)
        with self.assertRaises(MekoNotConnected):
            store.list()

    def test_add_success_promotes_to_shared_knowledge(self):
        record = self.store.add(make_record())
        self.assertEqual(record.metadata["meko_memory_id"],
                         "11111111-2222-3333-4444-555555555555")
        self.assertTrue(record.metadata["meko_promoted"])
        # Every authenticated request carried Bearer + User-Agent.
        for _method, url, headers, _payload in self.transport.requests:
            self.assertEqual(headers["Authorization"], "Bearer test-key-not-real")
            self.assertIn("User-Agent", headers)
        # memory_add targeted the datapack with metadata.
        add = next(p for _m, _u, _h, p in self.transport.requests
                   if p and p.get("params", {}).get("name") == "memory_add")
        args = add["params"]["arguments"]
        self.assertEqual(args["datapack_id"], "dp-1")
        self.assertEqual(json.loads(args["metadata"])["handoff_kind"],
                         "success")

    def test_state_note_stays_private(self):
        record = self.store.add(make_record(kind="state", agent_id="triage"))
        self.assertNotIn("meko_promoted", record.metadata)
        self.assertEqual(len(self.transport.memories), 1)
        self.assertEqual(self.transport.promoted, [])

    def test_search_merges_private_and_promoted_and_filters_scope(self):
        self.store.add(make_record())  # success -> promoted
        self.store.add(make_record(kind="state", agent_id="triage",
                                   title="Auditing SSO config"))
        self.store.add(make_record(
            resource="tenant:otherco/auth/sso", title="Other client SSO fix"))
        hits = self.store.search(
            "SSO certificate", kinds=("success", "state"),
            scope_project="northwind", scope_topic="auth",
        )
        kinds = sorted(r.kind for r, _s in hits)
        self.assertEqual(kinds, ["state", "success"])
        for record, _score in hits:
            self.assertEqual(record.scope_project, "northwind")

    def test_list_get_and_evidence_round_trip(self):
        added = self.store.add(make_record())
        listed = self.store.list(kind="success")
        self.assertEqual([r.id for r in listed], [added.id])
        fetched = self.store.get(added.id)
        self.assertEqual(fetched.title, "SSO loop fixed")
        self.assertEqual(self.store.get_evidence(added.id),
                         "synthetic ticket text")
        self.assertIsNone(self.store.get("mem-does-not-exist"))

    def test_untrusted_records_excluded_from_search(self):
        # Shared+verified (so it promotes) but superseded: untrusted.
        self.store.add(make_record(status="superseded",
                                   superseded_by="mem-newer"))
        hits = self.store.search("SSO certificate", kinds=("success",))
        self.assertEqual(hits, [])
        hits = self.store.search("SSO certificate", kinds=("success",),
                                 include_untrusted=True)
        self.assertEqual(len(hits), 1)

    def test_health_check_is_unauthenticated(self):
        self.assertEqual(self.store.health_check()["status"], "ok")
        _m, _u, headers, _p = self.transport.requests[-1]
        self.assertNotIn("Authorization", headers)


if __name__ == "__main__":
    unittest.main()
