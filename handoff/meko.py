"""Live Meko adapter: Handoff memory on a real Meko datapack.

Verified live on 2026-12-19 against a dedicated datapack
(``handoff-contextcon``): datapack creation, ``memory_add`` for the three
memory kinds, promotion of success/failure records into shared knowledge,
recall through ``memory_search`` + ``knowledgebase_search``, and artifact
store/read with digest check. All data written was synthetic.

Meko facts this adapter is built on (official docs, docs.mekodata.ai, and
the hosted MCP server's own tool schemas):

- REST base URL: https://api.mekodata.ai/api/v1
- Hosted MCP server: https://mcp.mekodata.ai/mcp (Streamable HTTP)
- Authentication: ``Authorization: Bearer <api key>`` plus a mandatory
  ``User-Agent`` header. An ``X-API-Key`` header does not authenticate.
- Memory add/search and knowledge search are MCP-only; datapack
  create/read, memory promotion and artifacts are REST. Every MCP memory
  tool requires a ``conversation_id`` (from ``conversation_create``) for
  trace nesting; the adapter creates one conversation per store instance
  and reuses it.
- Memories start private. Promoting one moves it into the datapack's
  shared knowledge (collective memory) and removes the private row; the
  move cannot be undone. Promoted memories are then found through
  ``knowledgebase_search`` and ``memory_get_all(promoted=True)``, no
  longer through ``memory_search`` — so search here merges both sources.
- Artifacts are content-addressed by SHA-256 and read back byte-exact.

Mapping of Handoff operations to Meko concepts:

===========================  ================================================
Handoff operation            Meko concept
===========================  ================================================
One Handoff team             One datapack
Success / failure / fact /   ``memory_add``, then promote to shared
decision record              knowledge once shared + verified
Private raw draft            Private memory, never promoted until the
                             consolidation pass verifies it
State note (coordination)    Private structured memory every agent reads
                             before executing (cross-agent search)
Scope (client/topic)         Serialized in the record + memory metadata;
                             filtered client-side before relevance, so
                             clients never mix
Decision trace / audit       Artifact (versioned, digest-checked)
Verbatim evidence            Inside the serialized record, digest-checked;
                             also storable as an artifact
Trust metadata               Serialized in the record (see below);
(provenance/confidence/      recall filters to active, in-window,
validity/status)             trusted records only, client-side
===========================  ================================================

Honest limits: Meko memories are free text plus a metadata JSON string;
there is no native schema for Handoff kinds, scope, trust status or
evidence. The full structured record is therefore serialized as JSON
inside the memory text (after a human-readable header) and parsed back
on read, with kind/scope duplicated into memory metadata for filtering
and inspection in the Meko portal. Scope and trust filtering happen
client-side after retrieval, not inside Meko's search. The solver is
still the deterministic stand-in; no LLM is called by this adapter.

The API key comes from the ``MEKO_API_KEY`` environment variable only
(never hard-coded, never committed). The datapack id comes from the
constructor or ``MEKO_DATAPACK_ID``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional

from .models import PROMOTABLE_KINDS, MemoryRecord, tokenize
from .store import MemoryStore

REST_BASE_URL = "https://api.mekodata.ai/api/v1"
MCP_URL = "https://mcp.mekodata.ai/mcp"
USER_AGENT = "handoff-prototype/0.7"

RECORD_MARKER = "HANDOFF_RECORD_JSON:"
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)

# Transport: (method, url, headers, body_bytes) -> (status, headers, body).
# Injectable so unit tests run with a fake and no network.
Transport = Callable[[str, str, dict, Optional[bytes]], "tuple[int, dict, bytes]"]


class MekoNotConnected(RuntimeError):
    """Raised when the store has no API key / datapack configured."""


class MekoError(RuntimeError):
    """Raised when the Meko API returns an error."""


def _urllib_transport(method, url, headers, body):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise MekoError("redirect refused, verify the endpoint")

    request = urllib.request.Request(url, method=method, data=body)
    for name, value in headers.items():
        request.add_header(name, value)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=60) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


# -- record serialization ----------------------------------------------------


def record_to_dict(record: MemoryRecord) -> dict:
    return {
        "id": record.id,
        "kind": record.kind,
        "agent_id": record.agent_id,
        "title": record.title,
        "summary": record.summary,
        "detail": record.detail,
        "resource": record.resource,
        "tags": list(record.tags),
        "metadata": record.metadata,
        "scope_project": record.scope_project,
        "scope_topic": record.scope_topic,
        "visibility": record.visibility,
        "verified": record.verified,
        "evidence": record.evidence,
        "source_ids": list(record.source_ids),
        "provenance": record.provenance,
        "confidence": record.confidence,
        "valid_from": record.valid_from,
        "valid_until": record.valid_until,
        "ttl_seconds": record.ttl_seconds,
        "status": record.status,
        "superseded_by": record.superseded_by,
        "status_reason": record.status_reason,
        "trust_history": record.trust_history,
        "created_at": record.created_at,
    }


def record_from_dict(data: dict) -> MemoryRecord:
    data = dict(data)
    data["tags"] = tuple(data.get("tags", ()))
    data["source_ids"] = tuple(data.get("source_ids", ()))
    return MemoryRecord(**data)


def serialize_record(record: MemoryRecord) -> str:
    """Human-readable header + the full structured record as JSON."""
    return (
        f"[handoff:{record.kind}] {record.title}\n{record.summary}\n\n"
        f"{RECORD_MARKER}{json.dumps(record_to_dict(record), ensure_ascii=False)}"
    )


def parse_record_text(text: str) -> Optional[MemoryRecord]:
    """Recover a Handoff record from Meko memory text, or None if the
    memory was not written by Handoff (foreign memories are skipped,
    never guessed at)."""
    if not text or RECORD_MARKER not in text:
        return None
    payload = text.split(RECORD_MARKER, 1)[1].strip()
    try:
        return record_from_dict(json.loads(payload))
    except (ValueError, TypeError):
        return None


def record_metadata(record: MemoryRecord) -> dict:
    """Kind/scope duplicated into native Meko memory metadata."""
    return {
        "handoff_kind": record.kind,
        "handoff_record_id": record.id,
        "scope_project": record.scope_project,
        "scope_topic": record.scope_topic,
        "synthetic": bool(record.metadata.get("synthetic", False)),
    }


class MekoMemoryStore(MemoryStore):
    """MemoryStore backed by a live Meko datapack (REST + hosted MCP)."""

    def __init__(
        self,
        datapack_id: Optional[str] = None,
        base_url: str = REST_BASE_URL,
        mcp_url: str = MCP_URL,
        api_key_env: str = "MEKO_API_KEY",
        datapack_env: str = "MEKO_DATAPACK_ID",
        agent_id: str = "handoff",
        transport: Optional[Transport] = None,
        conversation_id: Optional[str] = None,
    ) -> None:
        self.datapack_id = datapack_id or os.environ.get(datapack_env)
        self.base_url = base_url.rstrip("/")
        self.mcp_url = mcp_url
        self.agent_id = agent_id
        self._api_key = os.environ.get(api_key_env)
        self._transport = transport or _urllib_transport
        self._conversation_id = conversation_id
        self._mcp_session_id: Optional[str] = None
        self._mcp_ready = False
        self._rpc_id = 0
        self.last_search_scanned = 0
        self._list_cache: Optional[list[MemoryRecord]] = None

    @property
    def conversation_id(self) -> Optional[str]:
        """MCP conversation id once created (visible trace id)."""
        return self._conversation_id

    # -- plumbing -------------------------------------------------------------

    def _require(self) -> None:
        if not self._api_key:
            raise MekoNotConnected(
                "MEKO_API_KEY is not set; supply the key through the "
                "environment (never commit it)"
            )
        if not self.datapack_id:
            raise MekoNotConnected(
                "no datapack configured; pass datapack_id or set "
                "MEKO_DATAPACK_ID"
            )

    def _headers(self, authenticated: bool = True) -> dict:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _rest(self, method: str, path: str, body: Optional[dict] = None,
              authenticated: bool = True) -> dict:
        headers = self._headers(authenticated)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, _resp_headers, raw = self._transport(
            method, self.base_url + path, headers, data
        )
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            payload = {}
        if status >= 400 or payload.get("error"):
            error = payload.get("error") or {}
            raise MekoError(
                f"{method} {path} -> HTTP {status} "
                f"{error.get('code', '')} {error.get('message', '')}".strip()
            )
        return payload.get("data", payload)

    def _mcp_rpc(self, method: str, params: Optional[dict] = None,
                 notify: bool = False) -> dict:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self._rpc_id += 1
            payload["id"] = self._rpc_id
        headers = self._headers()
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json, text/event-stream"
        if self._mcp_session_id:
            headers["Mcp-Session-Id"] = self._mcp_session_id
        status, resp_headers, raw = self._transport(
            "POST", self.mcp_url, headers, json.dumps(payload).encode("utf-8")
        )
        for name, value in resp_headers.items():
            if name.lower() == "mcp-session-id" and value:
                self._mcp_session_id = value
        reply = self._parse_mcp_body(raw.decode("utf-8", "replace"))
        if status >= 400 or reply.get("error"):
            raise MekoError(f"MCP {method} -> HTTP {status}: {reply.get('error')}")
        return reply.get("result", {})

    @staticmethod
    def _parse_mcp_body(text: str) -> dict:
        """Accept a plain JSON body or an SSE stream of data: lines."""
        text = text.strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            pass
        result: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:") and line[5:].strip():
                try:
                    result = json.loads(line[5:].strip())
                except ValueError:
                    continue
        return result

    def _mcp_call(self, tool: str, arguments: dict) -> Any:
        self._require()
        if not self._mcp_ready:
            self._mcp_rpc(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "handoff-prototype",
                                   "version": "0.7.0"},
                },
            )
            self._mcp_rpc("notifications/initialized", {}, notify=True)
            self._mcp_ready = True
        result = self._mcp_rpc(
            "tools/call", {"name": tool, "arguments": arguments}
        )
        if result.get("isError"):
            raise MekoError(f"MCP tool {tool} failed: {result.get('content')}")
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except (ValueError, KeyError):
                    return item.get("text")
        return result

    def _conversation(self) -> str:
        if self._conversation_id is None:
            created = self._mcp_call(
                "conversation_create",
                {
                    "agent_id": self.agent_id,
                    "title": "Handoff memory operations",
                    "datapack_id": self.datapack_id,
                    "metadata": json.dumps({"project": "handoff"}),
                },
            )
            self._conversation_id = created["id"]
        return self._conversation_id

    # -- datapack / artifacts (REST) ------------------------------------------

    def health_check(self) -> dict:
        """Unauthenticated GET /health with a User-Agent."""
        return self._rest("GET", "/health", authenticated=False)

    def describe_datapack(self) -> dict:
        self._require()
        return self._rest("GET", f"/datapacks/{self.datapack_id}")

    def create_datapack(self, name: str, description: str = "") -> dict:
        """Create a datapack and point this store at it."""
        if not self._api_key:
            raise MekoNotConnected("MEKO_API_KEY is not set")
        body: dict[str, Any] = {"name": name}
        if description:
            body["description"] = description
        data = self._rest("POST", "/datapacks", body)
        self.datapack_id = data["datapack_id"]
        return data

    def put_artifact(self, filename: str, content: bytes,
                     content_type: str = "application/json") -> dict:
        """Store bytes as a content-addressed artifact (audits/evidence)."""
        self._require()
        return self._rest(
            "POST",
            f"/datapacks/{self.datapack_id}/artifacts",
            {
                "filename": filename,
                "content_type": content_type,
                "content_base64": base64.b64encode(content).decode("ascii"),
            },
        )

    def get_artifact(self, content_hash: str) -> bytes:
        self._require()
        data = self._rest(
            "GET", f"/datapacks/{self.datapack_id}/artifacts/{content_hash}"
        )
        encoded = data.get("content_base64") or data.get(
            "content_base64_large", ""
        )
        return base64.b64decode(encoded)

    # -- MemoryStore protocol ---------------------------------------------------

    def add(self, record: MemoryRecord) -> MemoryRecord:
        """memory_add, then promote shared+verified promotable kinds into
        shared knowledge (success/failure/fact/decision). State notes and
        private drafts stay private memories, readable cross-agent."""
        result = self._mcp_call(
            "memory_add",
            {
                "text": serialize_record(record),
                "conversation_id": self._conversation(),
                "agent_id": record.agent_id,
                "metadata": json.dumps(record_metadata(record)),
                "datapack_id": self.datapack_id,
            },
        )
        rows = result.get("results", []) if isinstance(result, dict) else []
        if rows and rows[0].get("id"):
            record.metadata["meko_memory_id"] = rows[0]["id"]
        if (
            record.kind in PROMOTABLE_KINDS
            and record.is_shared_verified
            and record.metadata.get("meko_memory_id")
        ):
            promoted = self._rest(
                "POST",
                "/promote-memories",
                {
                    "datapack_id": self.datapack_id,
                    "memory_ids": [record.metadata["meko_memory_id"]],
                },
            )
            record.metadata["meko_promoted"] = bool(
                promoted.get("inserted_ids") or promoted.get("updated_ids")
            )
        if self._list_cache is not None:
            self._list_cache = [
                r for r in self._list_cache if r.id != record.id
            ] + [record]
        return record

    def _list_rows(self, promoted: bool) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while True:
            result = self._mcp_call(
                "memory_get_all",
                {
                    "conversation_id": self._conversation(),
                    "datapack_id": self.datapack_id,
                    "promoted": promoted,
                    "page": page,
                    "page_size": 100,
                },
            )
            key = "promoted_memories" if promoted else "memories"
            batch = result.get(key, []) if isinstance(result, dict) else []
            rows.extend(batch)
            if len(batch) < 100:
                return rows
            page += 1

    def list(
        self,
        kind: Optional[str] = None,
        scope_project: Optional[str] = None,
        scope_topic: Optional[str] = None,
        visibility: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[MemoryRecord]:
        """All Handoff records in the datapack, private + promoted.

        Same filter signature as the local store, so agents/context run
        unchanged on either backend. Cached per store instance (kept in
        sync by ``add``); a fresh instance always re-reads Meko, which is
        what makes cross-session reuse/audit provable.
        """
        if self._list_cache is None:
            records: dict[str, MemoryRecord] = {}
            for promoted in (False, True):
                for row in self._list_rows(promoted):
                    record = parse_record_text(row.get("data", ""))
                    if record is None:
                        continue
                    record.metadata.setdefault(
                        "meko_memory_id", row.get("id"))
                    record.metadata["meko_promoted"] = promoted
                    records[record.id] = record
            self._list_cache = sorted(
                records.values(), key=lambda r: r.created_at)
        out = self._list_cache
        if kind is not None:
            out = [r for r in out if r.kind == kind]
        if scope_project is not None:
            out = [r for r in out if r.scope_project == scope_project]
        if scope_topic is not None:
            out = [r for r in out if r.scope_topic == scope_topic]
        if visibility is not None:
            out = [r for r in out if r.visibility == visibility]
        if status is not None:
            out = [r for r in out if r.status == status]
        return list(out)

    def get(self, record_id: str) -> Optional[MemoryRecord]:
        """By Handoff record id, or by Meko memory UUID."""
        if _UUID_RE.match(record_id or ""):
            try:
                result = self._mcp_call(
                    "memory_get_by_id",
                    {
                        "memory_id": record_id,
                        "conversation_id": self._conversation(),
                        "datapack_id": self.datapack_id,
                    },
                )
            except MekoError:
                result = None
            if isinstance(result, dict):
                text = result.get("memory") or result.get("data") or ""
                record = parse_record_text(text)
                if record is not None:
                    return record
        for record in self.list():
            if record.id == record_id or (
                record.metadata.get("meko_memory_id") == record_id
            ):
                return record
        return None

    def search(
        self,
        query: str,
        kinds: Iterable[str],
        limit: int = 10,
        scope_project: Optional[str] = None,
        scope_topic: Optional[str] = None,
        include_private: bool = False,
        include_untrusted: bool = False,
    ) -> list[tuple[MemoryRecord, float]]:
        """Merge memory_search (private) + knowledgebase_search (promoted
        shared knowledge), then apply kind/scope/trust filters client-side
        before relevance, mirroring the local store's contract."""
        kind_set = set(kinds)
        candidates: dict[str, MemoryRecord] = {}

        private = self._mcp_call(
            "memory_search",
            {
                "query": query,
                "conversation_id": self._conversation(),
                "agent_id": self.agent_id,
                "limit": max(limit * 3, 10),
                "datapack_id": self.datapack_id,
            },
        )
        for row in (private.get("results", []) if isinstance(private, dict)
                    else []):
            record = parse_record_text(row.get("memory", ""))
            if record is not None:
                record.metadata.setdefault("meko_memory_id", row.get("id"))
                candidates[record.id] = record

        shared = self._mcp_call(
            "knowledgebase_search",
            {
                "query": query,
                "conversation_id": self._conversation(),
                "agent_id": self.agent_id,
                "limit": max(limit * 3, 10),
                "datapack_id": self.datapack_id,
            },
        )
        for row in (shared.get("results", []) if isinstance(shared, dict)
                    else []):
            record = parse_record_text(row.get("chunk_text", ""))
            if record is not None:
                meta = row.get("metadata_filters") or {}
                record.metadata.setdefault(
                    "meko_memory_id", meta.get("memory_id"))
                record.metadata["meko_promoted"] = True
                candidates[record.id] = record

        def eligible(record: MemoryRecord) -> bool:
            if record.kind not in kind_set:
                return False
            if scope_project is not None and record.scope_project != scope_project:
                return False
            if scope_topic is not None and record.scope_topic != scope_topic:
                return False
            if include_private:
                return True
            if include_untrusted:
                return record.is_shared_verified
            return record.is_recallable()

        terms = tokenize(query)
        pool = [r for r in candidates.values() if eligible(r)]
        self.last_search_scanned = len(pool)
        scored = [(r, r.relevance(terms)) for r in pool]
        scored = [(r, s) for r, s in scored if s > 0]
        scored.sort(
            key=lambda pair: (pair[1], pair[0].confidence or 0.0,
                              pair[0].created_at),
            reverse=True,
        )
        return scored[:limit]

    def get_evidence(self, pointer: str) -> Optional[str]:
        record = self.get(pointer)
        if record is None or not record.evidence:
            return None
        return record.evidence


def _main(argv: list[str]) -> int:
    """Operator CLI: MEKO_API_KEY=... MEKO_DATAPACK_ID=... python -m handoff.meko"""
    store = MekoMemoryStore()
    command = argv[1] if len(argv) > 1 else "health"
    if command == "health":
        print(json.dumps(store.health_check(), indent=2))
    elif command == "describe":
        print(json.dumps(store.describe_datapack(), indent=2))
    elif command == "list":
        for record in store.list():
            print(f"{record.kind:10} {record.id}  {record.title}")
    elif command == "search" and len(argv) > 2:
        query = " ".join(argv[2:])
        for record, score in store.search(
            query, kinds=("success", "failure", "fact", "decision", "state")
        ):
            print(f"{score:.2f} {record.kind:10} {record.id}  {record.title}")
    else:
        print("usage: python -m handoff.meko <health|describe|list|search QUERY>")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(__import__("sys").argv))
