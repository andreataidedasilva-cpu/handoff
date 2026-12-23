"""Live-Meko demo tests with a fake transport (no network).

The fake keeps one shared datapack across store instances, so the test
proves the same cross-session property the live run shows: a fresh
Resolver reuses from shared knowledge with 0 solver calls, a fresh
Resolver avoids the recorded failure, and a fresh Auditor explains from
records alone.
"""

import hashlib
import json
import os
import unittest
import uuid
from unittest import mock

from handoff.live_demo import run_live_demo
from handoff.meko import MekoMemoryStore


class FakeMeko:
    """In-memory Meko: private memories, promoted knowledge, artifacts."""

    def __init__(self):
        self.memories = []
        self.promoted = []
        self.artifacts = {}
        self.conversations = 0

    def transport(self, method, url, headers, body):
        payload = json.loads(body) if body else None
        if "/artifacts/" in url and method == "GET":
            content_hash = url.rsplit("/", 1)[1]
            import base64
            return self._json(200, {"data": {
                "content_base64": base64.b64encode(
                    self.artifacts[content_hash]).decode()}})
        if url.endswith("/artifacts") and method == "POST":
            import base64
            raw = base64.b64decode(payload["content_base64"])
            content_hash = hashlib.sha256(raw).hexdigest()
            self.artifacts[content_hash] = raw
            return self._json(201, {"data": {
                "artifact_id": "art-1", "content_hash": content_hash,
                "filename": payload["filename"], "size_bytes": len(raw),
                "stored_in": "db"}})
        if url.endswith("/promote-memories"):
            ids = payload["memory_ids"]
            self.promoted.extend(
                r for r in self.memories if r["id"] in ids)
            self.memories = [r for r in self.memories
                             if r["id"] not in ids]
            return self._json(200, {"data": {
                "inserted_ids": ids, "updated_ids": [],
                "not_found_ids": []}})
        if "/datapacks/" in url and method == "GET":
            return self._json(200, {"data": {
                "datapack_id": "dp-test",
                "memory_count": len(self.memories),
                "knowledge_count": len(self.promoted),
                "collective_memory_count": len(self.promoted),
                "learnings_count": 0}})
        if "/mcp" in url:
            return self._mcp(payload)
        return self._json(404, {"error": {"code": "NOT_FOUND",
                                          "message": url}})

    @staticmethod
    def _json(status, obj, headers=None):
        return status, headers or {}, json.dumps(obj).encode()

    def _mcp(self, payload):
        method = payload["method"]
        if method == "initialize":
            return self._json(
                200, {"jsonrpc": "2.0", "id": payload["id"],
                      "result": {"protocolVersion": "2025-03-26"}},
                {"Mcp-Session-Id": "sess"})
        if method == "notifications/initialized":
            return 202, {}, b""
        tool = payload["params"]["name"]
        args = payload["params"]["arguments"]
        if tool == "conversation_create":
            self.conversations += 1
            result = {"id": f"conv-{self.conversations}"}
        elif tool == "memory_add":
            row = {"id": str(uuid.uuid4()), "data": args["text"]}
            self.memories.append(row)
            result = {"results": [{"id": row["id"], "event": "ADD"}]}
        elif tool == "memory_get_all":
            rows = self.promoted if args.get("promoted") else self.memories
            key = "promoted_memories" if args.get("promoted") else "memories"
            result = {key: rows}
        elif tool == "memory_search":
            result = {"results": [
                {"id": r["id"], "memory": r["data"]}
                for r in self.memories]}
        elif tool == "knowledgebase_search":
            result = {"results": [
                {"chunk_text": r["data"],
                 "metadata_filters": {"memory_id": r["id"]}}
                for r in self.promoted]}
        else:  # pragma: no cover
            raise AssertionError(tool)
        return self._json(200, {"jsonrpc": "2.0", "id": payload["id"],
                                "result": {"content": [{
                                    "type": "text",
                                    "text": json.dumps(result)}],
                                    "isError": False}})


class LiveDemoTest(unittest.TestCase):
    def test_agents_run_on_shared_datapack_across_sessions(self):
        fake = FakeMeko()
        with mock.patch.dict(os.environ, {"MEKO_API_KEY": "test-only"}):
            result = run_live_demo(
                lambda: MekoMemoryStore(
                    datapack_id="dp-test", transport=fake.transport),
                run_id="test1", sleeper=lambda _s: None)
        self.assertTrue(result["ok"], json.dumps(result, indent=2))
        phases = result["phases"]
        self.assertEqual(
            phases["triage_new_ticket"]["status"], "classified")
        solved = phases["resolver_solves_and_remembers"]
        self.assertTrue(solved["success"]["promoted_to_shared_knowledge"])
        self.assertTrue(solved["failure"]["promoted_to_shared_knowledge"])
        self.assertTrue(solved["success"]["meko_memory_id"])
        for note in solved["state_notes_private"]:
            self.assertFalse(note["promoted_to_shared_knowledge"])
        reused = phases["fresh_resolver_reuses"]
        self.assertEqual(reused["status"], "reused")
        self.assertEqual(reused["solver_calls"], 0)
        self.assertTrue(result["verification"]
                        ["failure_avoided_matches_recorded"])
        self.assertTrue(phases["fresh_auditor_explains"]["gaps_none"])
        self.assertTrue(result["artifact"]["read_back_byte_exact"])
        self.assertGreaterEqual(len(result["conversation_ids"]), 4)
        self.assertGreater(
            result["datapack_counts_after"]["knowledge_count"],
            result["datapack_counts_before"]["knowledge_count"])


if __name__ == "__main__":
    unittest.main()
