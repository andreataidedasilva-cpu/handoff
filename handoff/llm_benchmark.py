"""Small real-LLM experiment: new ticket vs. repeat ticket.

For each synthetic problem, a fresh Resolver solves it once (one real model
call when a key is configured), then a second fresh Resolver receives the
same problem again and must answer from shared success memory with zero
model calls. That pair is the whole claim of Handoff, measured with a real
model and API-reported token usage instead of simulation.

Run (key only via environment, never in code):
    DEEPSEEK_API_KEY=... python3 -m handoff.llm_benchmark --pairs 6

Offline smoke test with a fake transport (no network, no cost, no results
file written):
    python3 -m handoff.llm_benchmark --fake --pairs 3

Hard cap: at most 12 pairs, i.e. at most 12 real calls, each capped at
300 output tokens in handoff.llm. Expected cost for 6 pairs is about
one US cent at DeepSeek Flash prices; verify current pricing before a
larger run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agents import ResolverAgent
from .context import ContextBudget
from .coordination import CoordinationManager
from .llm import DeepSeekSolver, LLMNotConfigured
from .models import Ticket
from .store import LocalMemoryStore

MAX_PAIRS = 12

PROBLEMS = [
    ("SSO login loop after certificate rotation", "auth/sso",
     "Users are redirected in a loop after the identity provider rotated its signing certificate.",
     "Update SAML signing certificate and clear metadata cache", "update-saml-certificate"),
    ("Invoice PDF missing tax line", "billing/invoice-pdf",
     "Generated invoice PDFs omit the tax line for one tenant.",
     "Restore the tax line in the invoice template", "fix-invoice-template"),
    ("Dashboard chart loads slowly", "performance/dashboard",
     "The main dashboard chart takes 20 seconds because every widget queries separately.",
     "Batch widget queries and cache the aggregate", "batch-and-cache-queries"),
    ("New seat invite not received", "access/invites",
     "Invited users never receive the seat invitation email.",
     "Fix the invite queue worker and resend pending invites", "repair-invite-worker"),
    ("Webhook retries duplicating events", "integrations/webhooks",
     "Retried webhooks deliver the same event three times to the customer endpoint.",
     "Add idempotency keys to webhook deliveries", "webhook-idempotency-keys"),
    ("Mobile app crashes on upload", "mobile/upload",
     "The mobile app crashes when uploading photos larger than 10 MB.",
     "Downscale photos client-side before upload", "client-side-downscale"),
    ("Report export truncates columns", "reporting/export",
     "CSV report exports cut off the last two columns.",
     "Fix the export column mapping", "fix-export-mapping"),
    ("Two-factor codes rejected", "auth/two-factor",
     "Valid two-factor codes are rejected for users in one timezone.",
     "Fix server clock drift and widen the code window", "fix-clock-drift"),
    ("Refund stuck in pending state", "billing/refunds",
     "Refunds stay pending because the settlement webhook is not processed.",
     "Replay settlement webhooks and reconcile refunds", "replay-settlement-webhooks"),
    ("Search results stale after import", "performance/search",
     "Imported records do not appear in search until the next day.",
     "Trigger incremental index updates on import", "incremental-indexing"),
    ("Password reset email delayed", "auth/password-reset",
     "Password reset emails arrive 30 minutes late.",
     "Move reset emails to the priority queue", "priority-mail-queue"),
    ("API rate limit rejects valid clients", "integrations/rate-limit",
     "Valid API clients receive 429 responses far below their quota.",
     "Fix the per-client counter key collision", "fix-rate-limit-key"),
]


def _fake_transport(url: str, headers: dict, payload: dict) -> dict:
    return {
        "model": "fake-transport",
        "choices": [{"message": {"content": (
            "Applied the targeted fix from the chosen approach and verified "
            "it with synthetic checks; the ticket is resolved and recorded "
            "for reuse."
        )}}],
        "usage": {"prompt_tokens": 320, "completion_tokens": 40,
                  "total_tokens": 360},
    }


def run(pairs: int, solver: DeepSeekSolver) -> dict:
    if not 1 <= pairs <= MAX_PAIRS:
        raise ValueError(f"pairs must be between 1 and {MAX_PAIRS}")
    store = LocalMemoryStore()
    coordinator = CoordinationManager(store, lock_ttl_seconds=300)
    budget = ContextBudget(store)
    rows = []
    for i, (title, topic, body, action, approach) in enumerate(PROBLEMS[:pairs]):
        resource = f"tenant:synthetic-{i}/{topic}"
        first_ticket = Ticket(
            id=f"LLM-{i:02d}A", title=title, body=body, resource=resource,
            requested_action=action, proposed_approach=approach,
        )
        repeat_ticket = Ticket(
            id=f"LLM-{i:02d}B", title=title,
            body=body + " (reported again by another user)",
            resource=resource, requested_action=action,
            proposed_approach=approach,
        )
        first = ResolverAgent(
            "resolver-first", store, coordinator, budget, solver=solver
        ).solve(first_ticket)
        repeat = ResolverAgent(
            "resolver-fresh", store, coordinator, budget, solver=solver
        ).solve(repeat_ticket)
        rows.append({
            "problem": title,
            "first_status": first.status,
            "first_real_calls": first.real_model_calls,
            "first_usage": first.model_usage,
            "repeat_status": repeat.status,
            "repeat_real_calls": repeat.real_model_calls,
            "repeat_cited": repeat.citations,
        })
    usage_keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    totals = {
        key: sum(int(r["first_usage"].get(key, 0)) for r in rows)
        for key in usage_keys
    }
    return {
        "experiment": "real LLM: new ticket vs repeat ticket",
        "synthetic_data_only": True,
        "pairs": pairs,
        "real_model_calls": sum(r["first_real_calls"] + r["repeat_real_calls"]
                                for r in rows),
        "repeat_reused": sum(1 for r in rows if r["repeat_status"] == "reused"),
        "repeat_zero_calls": sum(1 for r in rows if r["repeat_real_calls"] == 0),
        "api_reported_usage_totals": totals,
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=6,
                        help=f"problem pairs, 1..{MAX_PAIRS} (default 6)")
    parser.add_argument("--fake", action="store_true",
                        help="offline smoke test, no network or cost")
    parser.add_argument("--out", default="benchmark/real_llm_results.json",
                        help="results file (real mode only)")
    args = parser.parse_args(argv)
    if args.fake:
        solver = DeepSeekSolver(api_key="fake", transport=_fake_transport)
    else:
        solver = DeepSeekSolver()
        if not solver.api_key:
            print(
                "DEEPSEEK_API_KEY is not set, so no real call was made.\n"
                "Create a dedicated key at platform.deepseek.com, export it "
                "in your shell (never paste it in chat or code), then rerun:\n"
                "  python3 -m handoff.llm_benchmark --pairs 6",
                file=sys.stderr,
            )
            return 2
    try:
        result = run(args.pairs, solver)
    except (ValueError, LLMNotConfigured, RuntimeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    mode = "FAKE transport (offline smoke test, not a result)" if args.fake \
        else f"real model: {solver.model}"
    print(f"Handoff real-LLM experiment — {mode}")
    for row in result["rows"]:
        usage = row["first_usage"]
        print(
            f"- {row['problem']}: first={row['first_status']} "
            f"({row['first_real_calls']} call, {usage.get('total_tokens', '?')} tokens), "
            f"repeat={row['repeat_status']} ({row['repeat_real_calls']} calls)"
        )
    print(
        f"Pairs: {result['pairs']} | real calls: {result['real_model_calls']} | "
        f"repeats reused: {result['repeat_reused']}/{result['pairs']} | "
        f"repeats with zero calls: {result['repeat_zero_calls']}/{result['pairs']} | "
        f"API-reported tokens: {result['api_reported_usage_totals']}"
    )
    if not args.fake:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"Saved {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
