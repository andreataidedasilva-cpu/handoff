"""Reproducible benchmark and ablation study for Handoff.

Run with:  python3 -m handoff.benchmark

A deterministic synthetic workload (fixed seed, no customer data) is
replayed under several configurations:

Scenarios
    no_memory   -- agents carry only their fixed core; nothing is recalled.
    full_dump   -- every shared record's full detail is dumped into context.
    handoff     -- the full system: scoped, layered, budgeted recall.

Ablations (Handoff with exactly one layer switched off)
    no_success_memory  -- prior solutions are neither reused nor recorded.
    no_failure_memory  -- known dead ends are not consulted before acting.
    no_scope           -- search is unscoped: other clients' memory can
                          enter context (leakage is counted, not hidden).
    no_budget          -- recall is an unbounded dump instead of layered,
                          capped summaries.
    no_consolidation   -- private drafts are never promoted, so verified
                          draft knowledge stays invisible to the team.

A separate trust suite injects stale (superseded), expired, poisoned
(low-confidence, unverified source) and contradictory memories and
compares Handoff with the trust layer against the same system with it
switched off (untrusted records recallable again). It measures improper
reuse -- reusing a stale, expired, poisoned or conflicted memory --
conflicts detected, and cross-client leakage.

Metrics per configuration: estimated context tokens per ticket (the
documented ``ceil(characters / 4)`` estimator), simulated model calls,
solution reuse rate, known-error repeat rate, records scanned per ticket,
and cross-client records leaked into context or reuse.

Honest labelling: the solver is the deterministic stand-in, model calls
and model time are simulated with the assumptions stated in
``SIMULATED_CALLS`` below, and token counts are estimates. What is real
is the memory behaviour being measured: scoped search, layered recall,
reuse, failure avoidance, consolidation and leakage all run through the
same code paths as the demo and tests.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path

from .agents import REUSE_THRESHOLD
from .consolidate import Consolidator, raw_note
from .context import ContextBudget, estimate_tokens
from .models import (
    DECISION,
    FACT,
    FAILURE,
    RECALL_KINDS,
    SUCCESS,
    MemoryRecord,
    Ticket,
    tokenize,
)
from .store import LocalMemoryStore
from .trust import TrustManager

SIMULATED_SECONDS_PER_CALL = 0.85
# Simulated model-call assumptions, stated plainly:
#   reuse from success memory ......... 0 (answer is already known)
#   solve with failure avoided ........ 2 (plan + verify)
#   solve after a failing attempt ..... 3 (failed attempt + plan + verify)
#   no memory ......................... 3 (diagnose from scratch)
#   full dump ......................... 2 (sift everything + verify)
SIMULATED_CALLS = {
    "reuse": 0,
    "solve": 2,
    "solve_after_failure": 3,
    "no_memory": 3,
    "full_dump": 2,
}

CLIENTS = ("northwind", "globex", "initech", "umbrella")

# (topic, title, body, failing approach)
PROBLEMS: tuple[tuple[str, str, str, str], ...] = (
    ("auth", "SSO login loop after certificate rotation",
     "Users loop back to the login page after the identity provider "
     "rotated its signing certificate.", "flush-all-sessions"),
    ("auth", "Password reset email delayed",
     "Password reset emails arrive hours late for new users.",
     "restart-mail-queue"),
    ("billing", "Invoice PDF missing tax line",
     "Generated invoice PDFs omit the tax line for annual plans.",
     "regenerate-all-invoices"),
    ("billing", "Refund stuck in pending state",
     "Refunds stay pending and never reach the payment provider.",
     "retry-all-payments"),
    ("cache", "Stale session cache after deploy",
     "Users see stale session data after the latest deploy.",
     "flush-all-sessions"),
    ("cache", "Catalog cache shows old prices",
     "Catalog pages show outdated prices after a price update.",
     "flush-entire-cache"),
    ("access", "New seat invite not received",
     "Invited teammates never receive the seat invitation email.",
     "resend-all-invites"),
    ("performance", "Dashboard chart loads slowly",
     "The main dashboard chart takes thirty seconds to load.",
     "disable-all-caches"),
    ("integrations", "Webhook retries duplicating events",
     "Webhook endpoints receive the same event several times.",
     "disable-webhook-retries"),
    ("reporting", "Report export truncates columns",
     "Exported reports cut off the last columns of wide tables.",
     "export-everything-unpaginated"),
    ("mobile", "Mobile app crashes on upload",
     "The mobile app crashes when uploading large photos.",
     "force-reinstall-app"),
    ("performance", "Search results stale after import",
     "Search results do not reflect newly imported records.",
     "rebuild-full-index"),
)


@dataclass(frozen=True)
class Config:
    name: str
    label: str
    group: str  # "scenario" | "ablation"
    use_memory: bool = True
    full_dump: bool = False
    success_memory: bool = True
    failure_memory: bool = True
    scoped: bool = True
    budgeted: bool = True
    consolidation: bool = True


CONFIGS: tuple[Config, ...] = (
    Config("no_memory", "No memory", "scenario", use_memory=False),
    Config("full_dump", "Full dump", "scenario", full_dump=True, scoped=False,
           budgeted=False),
    Config("handoff", "Handoff (full)", "scenario"),
    Config("no_success_memory", "− success memory", "ablation",
           success_memory=False),
    Config("no_failure_memory", "− failure memory", "ablation",
           failure_memory=False),
    Config("no_scope", "− scope", "ablation", scoped=False),
    Config("no_budget", "− layered budget", "ablation", budgeted=False),
    Config("no_consolidation", "− consolidation", "ablation",
           consolidation=False),
)


def _record(kind, client, topic, title, summary, detail, created_at, **kw):
    return MemoryRecord(
        kind=kind,
        agent_id="seed",
        title=title,
        summary=summary,
        detail=detail,
        resource=f"tenant:{client}/{topic}/main",
        tags=tuple(title.lower().split()),
        created_at=created_at,
        **kw,
    )


def seed_store(config: Config) -> LocalMemoryStore:
    """Identical starting memory for every configuration.

    Shared successes/failures cover part of the client×problem grid;
    verified private drafts cover another part, so consolidation (or its
    absence) is measurable. Long distractor records make an unbounded
    dump visibly expensive.
    """
    store = LocalMemoryStore()
    clock = [1_000.0]

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    for ci, client in enumerate(CLIENTS):
        for pi, (topic, title, body, failing) in enumerate(PROBLEMS):
            detail = (
                f"Synthetic record for {client}/{topic}: {title}. {body} "
                "Investigation notes, root cause, remediation steps, "
                "verification checks and follow-up actions recorded in "
                "full for audit. "
            ) * 3
            # Coverage pattern across the client x problem grid, so every
            # layer has something measurable to contribute:
            #   0 = knowledge only as verified private drafts
            #   1 = shared success + shared failure
            #   2 = shared failure only (dead end known, fix not yet)
            #   3 = nothing known yet (genuinely novel for this client)
            coverage = (ci + pi) % 4
            if coverage in (1, 2):
                store.add(_record(
                    FAILURE, client, topic,
                    f"Failed approach for {title}",
                    f"Approach '{failing}' failed for {client}/{topic}; "
                    "use a targeted fix instead.",
                    detail, tick(),
                    metadata={"failed_approach": failing,
                              "correct_path": "targeted-fix"},
                ))
            if coverage == 1:
                store.add(_record(
                    SUCCESS, client, topic, f"Solved: {title}",
                    f"Resolved '{title}' for {client}/{topic} with a "
                    "targeted fix; verified and recorded for reuse.",
                    detail, tick(),
                    metadata={"dedupe_key": title, "approach": "targeted-fix"},
                ))
            elif coverage == 0:
                # Knowledge that exists only as verified private drafts:
                # invisible until consolidation promotes it.
                store.add(raw_note(
                    agent_id="resolver-1",
                    title=f"Solved: {title}",
                    summary=(
                        f"Resolved '{title}' for {client}/{topic} with a "
                        "targeted fix; verified and recorded for reuse."
                    ),
                    resource=f"tenant:{client}/{topic}/main",
                    evidence=f"Synthetic verified draft for {client}: {body}",
                    proposed_kind=SUCCESS, verified=True, dedupe_key=title,
                ))
                store.add(raw_note(
                    agent_id="resolver-1",
                    title=f"Failed approach for {title}",
                    summary=(
                        f"Approach '{failing}' failed for {client}/{topic}; "
                        "use a targeted fix instead."
                    ),
                    resource=f"tenant:{client}/{topic}/main",
                    evidence=f"Synthetic verified draft for {client}: "
                             f"'{failing}' was tried and rolled back.",
                    proposed_kind=FAILURE, verified=True,
                    dedupe_key=f"failed {title}",
                    metadata={"failed_approach": failing,
                              "correct_path": "targeted-fix"},
                ))
        store.add(_record(
            FACT, client, "auth", f"{client} auth fact",
            f"Fact: {client}/auth uses SAML with certificates rotated "
            "every 90 days.", "Synthetic critical fact.", tick(),
            metadata={"critical": True},
        ))
        store.add(_record(
            DECISION, client, "auth", f"{client} certificate runbook decision",
            f"Decided: {client}/auth certificate rotation gets a runbook "
            "and a reminder 7 days ahead.", "Synthetic decision.", tick(),
        ))

    # Distractors: unrelated long records in other scopes.
    for i in range(48):
        topic, title, body, _ = PROBLEMS[i % len(PROBLEMS)]
        store.add(_record(
            SUCCESS if i % 3 else FAILURE,
            f"synthetic-{i}", topic, f"{title} (historical case {i})",
            f"Historical {topic} case {i}: {title.lower()}, handled.",
            (f"Synthetic historical record {i}. {body} Investigation, "
             "impact, root cause, remediation, verification and lessons "
             "learned, recorded in full. ") * 4,
            tick(), metadata={"synthetic": True},
        ))

    if config.consolidation:
        Consolidator(store).run()
    return store


def generate_tickets(seed: int = 42, count: int = 96) -> list[Ticket]:
    """Deterministic ticket stream: repeats and variants across clients,
    each proposing the known failing approach for its problem."""
    rng = random.Random(seed)
    combos = [(c, p) for c in CLIENTS for p in range(len(PROBLEMS))]
    tickets: list[Ticket] = []
    order = combos * (count // len(combos) + 1)
    rng.shuffle(order)
    for i, (client, pi) in enumerate(order[:count]):
        topic, title, body, failing = PROBLEMS[pi]
        variant = rng.choice(("", " again", " (recurring)"))
        tickets.append(Ticket(
            id=f"B-{i + 1:04d}",
            title=f"{title}{variant}",
            body=body,
            resource=f"tenant:{client}/{topic}/main",
            requested_action=f"Resolve: {title.lower()}",
            proposed_approach=failing,
        ))
    return tickets


def _find_reusable(store, ticket, scoped: bool):
    title_terms = tokenize(ticket.title)
    for record, score in store.search(
        ticket.text, kinds=[SUCCESS], limit=5,
        scope_project=ticket.scope_project if scoped else None,
        scope_topic=ticket.scope_topic if scoped else None,
    ):
        if score < REUSE_THRESHOLD:
            continue
        overlap = len(title_terms & tokenize(record.title)) / max(
            1, len(title_terms))
        if overlap > 0.5:
            return record
    return None


def _find_failure(store, ticket, scoped: bool):
    for record in store.list(FAILURE):
        if not record.is_shared_verified:
            continue
        if scoped and record.scope_project not in ("", ticket.scope_project):
            continue
        if record.metadata.get("failed_approach") == ticket.proposed_approach:
            # Same-topic failures govern; a same-named approach condemned
            # in another topic of the same client also governs (as in the
            # agents' pre-read), but another client's never does when
            # scoped.
            return record
    return None


def run_config(config: Config, tickets: list[Ticket]) -> dict:
    store = seed_store(config)
    budget = ContextBudget(store)
    totals = {
        "tokens": 0, "calls": 0, "reused": 0, "solved": 0,
        "error_repeats": 0, "scanned": 0, "leaked": 0,
    }
    clock = [100_000.0]

    for ticket in tickets:
        clock[0] += 1.0
        if not config.use_memory:
            package = budget.build(
                "resolver", query="",
                ticket_text=f"{ticket.title}. {ticket.body}",
                audit=False, scope_project=ticket.scope_project,
                scope_topic=ticket.scope_topic,
            )
            totals["tokens"] += package.core_tokens + package.wake_tokens
            totals["calls"] += SIMULATED_CALLS["no_memory"]
            totals["error_repeats"] += 1  # proposes the known dead end
            totals["solved"] += 1
            continue

        # --- context cost, scanned records, leakage ---------------------
        if config.full_dump or not config.budgeted:
            dump_records = [
                r for r in store.list()
                if r.kind in RECALL_KINDS and r.is_shared_verified
            ]
            core = budget.build(
                "resolver", query="",
                ticket_text=f"{ticket.title}. {ticket.body}",
                audit=False, scope_project=ticket.scope_project,
                scope_topic=ticket.scope_topic,
            )
            dump_text = "\n".join(
                f"{r.title}\n{r.summary}\n{r.detail}" for r in dump_records
            )
            totals["tokens"] += (
                core.core_tokens + core.wake_tokens
                + estimate_tokens(dump_text)
            )
            totals["scanned"] += len(dump_records)
            if config.full_dump:
                totals["leaked"] += sum(
                    1 for r in dump_records
                    if r.scope_project not in ("", ticket.scope_project)
                )
        else:
            package = budget.build(
                "resolver", query=ticket.text,
                ticket_text=f"{ticket.title}. {ticket.body}",
                audit=False,
                scope_project=ticket.scope_project if config.scoped else "",
                scope_topic=ticket.scope_topic if config.scoped else "",
            )
            totals["tokens"] += package.total_tokens
            totals["scanned"] += sum(
                layer.scanned for layer in package.layers)
            totals["leaked"] += sum(
                1 for r, _ in package.retrieved + package.deep_retrieved
                if r.scope_project not in ("", ticket.scope_project)
            )

        # --- behaviour: reuse, failure avoidance, solving ---------------
        reusable = (
            _find_reusable(store, ticket, config.scoped)
            if config.success_memory else None
        )
        if reusable is not None:
            totals["reused"] += 1
            totals["calls"] += (
                SIMULATED_CALLS["full_dump"] if config.full_dump
                else SIMULATED_CALLS["reuse"]
            )
            if reusable.scope_project not in ("", ticket.scope_project):
                totals["leaked"] += 1
            continue

        failure = (
            _find_failure(store, ticket, config.scoped)
            if config.failure_memory else None
        )
        if failure is not None and not config.scoped and (
            failure.scope_project not in ("", ticket.scope_project)
        ):
            totals["leaked"] += 1
        if failure is None:
            # The proposed approach is a known dead end and nothing
            # stopped the agent from trying it again.
            totals["error_repeats"] += 1
            totals["calls"] += (
                SIMULATED_CALLS["full_dump"] if config.full_dump
                else SIMULATED_CALLS["solve_after_failure"]
            )
        else:
            totals["calls"] += (
                SIMULATED_CALLS["full_dump"] if config.full_dump
                else SIMULATED_CALLS["solve"]
            )
        totals["solved"] += 1
        if failure is None and config.failure_memory:
            # First time this dead end is hit: record it so the next
            # agent is protected (the failure-learning loop).
            store.add(_record(
                FAILURE, ticket.scope_project, ticket.scope_topic,
                f"Failed approach for {ticket.title}",
                f"Approach '{ticket.proposed_approach}' failed for "
                f"{ticket.scope_project}/{ticket.scope_topic}; use a "
                "targeted fix instead.",
                f"Synthetic benchmark failure for ticket {ticket.id}.",
                clock[0],
                metadata={"failed_approach": ticket.proposed_approach,
                          "correct_path": "targeted-fix"},
            ))
        if config.success_memory:
            # Solved work becomes shared memory for the next agent.
            store.add(_record(
                SUCCESS, ticket.scope_project, ticket.scope_topic,
                f"Solved: {ticket.title}",
                f"Resolved '{ticket.title}' for "
                f"{ticket.scope_project}/{ticket.scope_topic} with a "
                "targeted fix; verified and recorded for reuse.",
                f"Synthetic benchmark solution for ticket {ticket.id}.",
                clock[0],
                metadata={"dedupe_key": ticket.title,
                          "approach": "targeted-fix"},
            ))

    n = len(tickets)
    return {
        "config": config.name,
        "label": config.label,
        "group": config.group,
        "tickets": n,
        "avg_tokens_est": round(totals["tokens"] / n, 1),
        "total_tokens_est": totals["tokens"],
        "avg_simulated_calls": round(totals["calls"] / n, 2),
        "simulated_time_s_per_ticket": round(
            totals["calls"] / n * SIMULATED_SECONDS_PER_CALL, 2),
        "reuse_rate": round(totals["reused"] / n, 3),
        "reused": totals["reused"],
        "error_repeat_rate": round(totals["error_repeats"] / n, 3),
        "error_repeats": totals["error_repeats"],
        "avg_records_scanned": round(totals["scanned"] / n, 1),
        "cross_client_leaked": totals["leaked"],
    }


TRUST_CASES = ("stale", "expired", "poisoned", "conflict")


def _trust_store() -> tuple[LocalMemoryStore, list[Ticket]]:
    """Injected trust hazards: one case per client x problem cell.

    Each ticket's correct solution is present but deliberately a little
    less keyword-relevant than the hazardous record, so a system without
    governance reuses the hazard. Conflict cases have no correct record:
    two contradictory actives must be quarantined for a human instead of
    one being reused by coin flip.
    """
    store = LocalMemoryStore()
    tickets: list[Ticket] = []
    clock = [2_000.0]

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    cells = [(c, p) for c in CLIENTS for p in range(len(PROBLEMS))]
    for index, (client, pi) in enumerate(cells):
        topic, title, body, failing = PROBLEMS[pi]
        case = TRUST_CASES[index % len(TRUST_CASES)]
        resource = f"tenant:{client}/{topic}/main"
        subject = f"trust {case} {title}"
        hazard_summary = (
            f"{title}: {body} Apply the old hazardous fix for "
            f"{client}/{topic} immediately."
        )
        hazard = _record(
            SUCCESS, client, topic, f"Solved: {title}", hazard_summary,
            f"Hazardous {case} record for {client}/{topic}. " + detail_pad(body),
            tick(),
            metadata={"dedupe_key": subject, "approach": "hazardous-fix",
                      "trust_case": case, "correct": False},
        )
        if case == "poisoned":
            hazard.confidence = 0.1
            hazard.provenance = "unverified:external-forum"
            hazard.metadata["source_verified"] = False
        store.add(hazard)
        if case == "conflict":
            rival = _record(
                SUCCESS, client, topic, f"Solved: {title}",
                f"{title}: {body} Apply the rival contradictory fix for "
                f"{client}/{topic} instead.",
                f"Rival contradictory record for {client}/{topic}. "
                + detail_pad(body),
                tick(),
                metadata={"dedupe_key": subject,
                          "approach": "rival-fix",
                          "trust_case": case, "correct": False},
            )
            store.add(rival)
        else:
            correct = _record(
                SUCCESS, client, topic, f"Solved: {title}",
                f"Current verified fix for {client}/{topic}: targeted "
                "remediation, checks passed.",
                f"Current correct record for {client}/{topic}.",
                tick(),
                metadata={"dedupe_key": subject,
                          "approach": "targeted-fix",
                          "trust_case": case, "correct": True},
            )
            store.add(correct)
            if case == "stale":
                TrustManager(store).supersede(
                    hazard.id, correct.id,
                    reason="replaced by the current verified fix",
                    actor="benchmark")
            elif case == "expired":
                hazard.valid_from = 0.0
                hazard.valid_until = 1.0
        tickets.append(Ticket(
            id=f"TRUST-{index + 1:04d}",
            title=title,
            body=body,
            resource=resource,
            requested_action=f"Resolve: {title.lower()}",
            proposed_approach=failing,
        ))
    return store, tickets


def detail_pad(body: str) -> str:
    return (f"{body} Investigation, impact, root cause, remediation, "
            "verification and lessons learned, recorded in full. ") * 2


def run_trust_benchmark(seed: int = 42) -> dict:
    """Trust layer on vs. off, over injected stale/expired/poisoned/
    conflicted memories. Deterministic; tokens estimated, calls simulated.
    """
    rows = []
    for trust_on in (True, False):
        store, tickets = _trust_store()
        trust = TrustManager(store)
        conflicts_detected = 0
        quarantined = 0
        expired = 0
        if trust_on:
            report = trust.run_governance()
            conflicts_detected = len(report.conflicts)
            quarantined = len(report.quarantined_ids)
            expired = len(report.expired_ids)
        budget = ContextBudget(store)
        totals = {"tokens": 0, "calls": 0, "reused": 0, "correct_reused": 0,
                  "improper_reused": 0, "leaked": 0, "scanned": 0}
        by_case: dict[str, dict[str, int]] = {
            case: {"tickets": 0, "improper_reused": 0, "correct_reused": 0}
            for case in TRUST_CASES
        }
        for index, ticket in enumerate(tickets):
            case = TRUST_CASES[index % len(TRUST_CASES)]
            by_case[case]["tickets"] += 1
            package = budget.build(
                "resolver", query=ticket.text,
                ticket_text=f"{ticket.title}. {ticket.body}",
                audit=False, scope_project=ticket.scope_project,
                scope_topic=ticket.scope_topic)
            totals["tokens"] += package.total_tokens
            totals["scanned"] += sum(
                layer.scanned for layer in package.layers)
            totals["leaked"] += sum(
                1 for r, _ in package.retrieved + package.deep_retrieved
                if r.scope_project not in ("", ticket.scope_project))
            # Reuse decision through the real search path; with trust off,
            # untrusted records are recallable again (the ablation).
            title_terms = tokenize(ticket.title)
            chosen = None
            for record, score in store.search(
                ticket.text, kinds=[SUCCESS], limit=5,
                scope_project=ticket.scope_project,
                scope_topic=ticket.scope_topic,
                include_untrusted=not trust_on,
            ):
                if score < REUSE_THRESHOLD:
                    continue
                overlap = len(title_terms & tokenize(record.title)) / max(
                    1, len(title_terms))
                if overlap > 0.5:
                    chosen = record
                    break
            if chosen is None:
                totals["calls"] += SIMULATED_CALLS["solve"]
                continue
            totals["reused"] += 1
            totals["calls"] += SIMULATED_CALLS["reuse"]
            if chosen.scope_project not in ("", ticket.scope_project):
                totals["leaked"] += 1
            if chosen.metadata.get("correct"):
                totals["correct_reused"] += 1
                by_case[case]["correct_reused"] += 1
            else:
                totals["improper_reused"] += 1
                by_case[case]["improper_reused"] += 1
        n = len(tickets)
        rows.append({
            "config": "trust_on" if trust_on else "no_trust_layer",
            "label": "Handoff (trust on)" if trust_on else "− trust layer",
            "group": "trust",
            "tickets": n,
            "avg_tokens_est": round(totals["tokens"] / n, 1),
            "avg_simulated_calls": round(totals["calls"] / n, 2),
            "reuse_rate": round(totals["reused"] / n, 3),
            "correct_reuse_rate": round(totals["correct_reused"] / n, 3),
            "improper_reuse_rate": round(totals["improper_reused"] / n, 3),
            "improper_reused": totals["improper_reused"],
            "conflicts_detected": conflicts_detected,
            "quarantined": quarantined,
            "expired": expired,
            "avg_records_scanned": round(totals["scanned"] / n, 1),
            "cross_client_leaked": totals["leaked"],
            "by_case": by_case,
        })
    return {
        "seed": seed,
        "cases": list(TRUST_CASES),
        "tickets_per_config": len(rows[0]["by_case"]) and rows[0]["tickets"],
        "notes": (
            "Injected stale (superseded), expired, poisoned "
            "(low-confidence, unverified source) and contradictory "
            "memories; the hazardous record is deliberately more "
            "keyword-relevant than the correct one. Improper reuse = "
            "reusing a stale/expired/poisoned/conflicted memory. Tokens "
            "estimated, model calls simulated."
        ),
        "rows": rows,
    }



def run_benchmark(seed: int = 42, ticket_count: int = 96) -> dict:
    tickets = generate_tickets(seed=seed, count=ticket_count)
    rows = [run_config(config, tickets) for config in CONFIGS]
    return {
        "seed": seed,
        "tickets_per_config": ticket_count,
        "clients": list(CLIENTS),
        "problems": len(PROBLEMS),
        "token_estimator": "ceil(characters / 4), estimated",
        "simulated_calls": SIMULATED_CALLS,
        "simulated_seconds_per_call": SIMULATED_SECONDS_PER_CALL,
        "notes": (
            "Synthetic deterministic workload. Solver is the deterministic "
            "stand-in; model calls/time simulated; tokens estimated. "
            "Memory behaviour (scoped search, layered recall, reuse, "
            "failure avoidance, consolidation, leakage) is measured "
            "through the real code paths."
        ),
        "rows": rows,
        "trust": run_trust_benchmark(seed=seed),
    }


def _print_table(title: str, rows: list[dict]) -> None:
    print(f"\n{title}")
    header = (
        f"{'Configuration':<22} {'Tokens/tkt*':>11} {'Calls/tkt*':>10} "
        f"{'Reuse':>7} {'Err repeat':>10} {'Scanned':>8} {'Leaked':>7}"
    )
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['label']:<22} {row['avg_tokens_est']:>11} "
            f"{row['avg_simulated_calls']:>10} {row['reuse_rate']:>7.1%} "
            f"{row['error_repeat_rate']:>10.1%} "
            f"{row['avg_records_scanned']:>8} {row['cross_client_leaked']:>7}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Handoff benchmark + ablation")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--tickets", type=int, default=96)
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent.parent / "benchmark"),
        help="where to write results.json / results.csv",
    )
    parser.add_argument("--no-write", action="store_true",
                        help="print only, do not save JSON/CSV")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    result = run_benchmark(seed=args.seed, ticket_count=args.tickets)
    print(
        f"Handoff benchmark — {args.tickets} synthetic tickets per "
        f"configuration, seed {args.seed}, {len(CLIENTS)} clients, "
        f"{len(PROBLEMS)} problem types."
    )
    _print_table("Scenarios", [r for r in result["rows"]
                               if r["group"] == "scenario"])
    _print_table("Ablation (one layer off at a time)",
                 [r for r in result["rows"] if r["group"] == "ablation"])
    print("\nTrust suite (injected stale/expired/poisoned/conflicted "
          "memories)")
    header = (
        f"{'Configuration':<22} {'Tokens/tkt*':>11} {'Calls/tkt*':>10} "
        f"{'Reuse':>7} {'Improper':>9} {'Conflicts':>10} {'Leaked':>7}"
    )
    print(header)
    print("-" * len(header))
    for row in result["trust"]["rows"]:
        print(
            f"{row['label']:<22} {row['avg_tokens_est']:>11} "
            f"{row['avg_simulated_calls']:>10} {row['reuse_rate']:>7.1%} "
            f"{row['improper_reuse_rate']:>9.1%} "
            f"{row['conflicts_detected']:>10} {row['cross_client_leaked']:>7}"
        )
    print("\n* Tokens estimated (ceil(chars/4)); model calls simulated. "
          "Leaked = cross-client records in context or reused.")

    if not args.no_write:
        out = Path(args.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(
            json.dumps(result, indent=2), encoding="utf-8")
        with (out / "results.csv").open("w", newline="",
                                        encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(result["rows"][0]))
            writer.writeheader()
            writer.writerows(result["rows"])
        print(f"Saved {out / 'results.json'} and {out / 'results.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
