"""Optional real-LLM solver for Handoff (DeepSeek, OpenAI-compatible).

The published prototype keeps its deterministic solver so judges can rerun
everything without an API key. This module is the opt-in real-model path:
when a solver is injected into ``ResolverAgent``, a genuinely new ticket is
solved by one real model call and the API-reported token usage is recorded
in shared memory. A repeated ticket is still answered from success memory
with zero model calls -- that contrast is the point of the experiment.

The API key is read only from the ``DEEPSEEK_API_KEY`` environment variable.
It is never written to disk, memory records, logs or results files.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

from .context import ContextPackage
from .models import Ticket

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
MAX_OUTPUT_TOKENS = 300

# Transport seam for tests: (url, headers, payload) -> parsed JSON dict.
Transport = Callable[[str, dict, dict], dict]


class LLMNotConfigured(RuntimeError):
    """Raised when no API key is available; message never contains a key."""


@dataclass
class LLMResponse:
    text: str
    model: str
    usage: dict = field(default_factory=dict)


def _urllib_transport(url: str, headers: dict, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Status only: an error body could echo request details.
        raise RuntimeError(f"DeepSeek API returned HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"DeepSeek API unreachable: {exc.reason}") from None


class DeepSeekSolver:
    """Callable solver with the signature ResolverAgent expects.

    ``solver(ticket, approach, context) -> (solution_text, usage_dict)``
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        transport: Optional[Transport] = None,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        self.model = model or os.environ.get("DEEPSEEK_MODEL", DEFAULT_MODEL)
        self.base_url = (
            base_url or os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL)
        ).rstrip("/")
        self.transport = transport or _urllib_transport
        self.max_output_tokens = max_output_tokens
        self.calls = 0

    def __call__(
        self, ticket: Ticket, approach: str, context: ContextPackage
    ) -> tuple[str, dict]:
        if not self.api_key:
            raise LLMNotConfigured(
                "DEEPSEEK_API_KEY is not set. Create a key at "
                "platform.deepseek.com, export it in your shell, and rerun. "
                "Never paste the key into code, chat or a results file."
            )
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are the Resolver agent in Handoff, a synthetic "
                        "support demo. Solve the ticket in at most 90 words: "
                        "state the concrete fix and how it was verified. Use "
                        "only the supplied context. Do not invent customer "
                        "data. All data is synthetic."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Ticket {ticket.id}: {ticket.title}\n"
                        f"Problem: {ticket.body}\n"
                        f"Resource: {ticket.resource}\n"
                        f"Requested action: {ticket.requested_action}\n"
                        f"Approach already chosen by protocol: {approach}\n\n"
                        f"Budgeted shared-memory context:\n{context.render()}"
                    ),
                },
            ],
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
            "stream": False,
            # deepseek-flash enables thinking mode by default; it burned
            # the whole 300-token cap on reasoning and returned empty
            # content in our first real call. Disable it explicitly.
            "thinking": {"type": "disabled"},
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        data = self.transport(
            f"{self.base_url}/chat/completions", headers, payload
        )
        self.calls += 1
        try:
            text = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError):
            raise RuntimeError("DeepSeek response had no message content") from None
        if not text:
            raise RuntimeError("DeepSeek response was empty")
        usage = dict(data.get("usage") or {})
        usage["model"] = data.get("model", self.model)
        return text, usage
