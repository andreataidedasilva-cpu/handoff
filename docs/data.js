window.HANDOFF_DEMO = {
  "title": "Handoff",
  "tagline": "Agents that remember, coordinate, and never solve it twice.",
  "honesty": "Synthetic data only. Token counts are estimates (ceil(characters / 4)). Model calls and model time are simulated; the solver is a deterministic stand-in. Memory behaviour \u2014 scoped search, layered recall, reuse, failure avoidance, coordination, consolidation, trust governance, leakage \u2014 is measured through the real code paths. Scenes 1-8 run offline; scene 9 is exported from a measured live run of the same agents on a real Meko datapack (benchmark/live_meko_results.json).",
  "agents": [
    {
      "name": "Triage",
      "role": "Classifies, searches memory first, reuses prior solutions."
    },
    {
      "name": "Resolver",
      "role": "Solves under the coordination protocol and records solution, evidence and trace."
    },
    {
      "name": "Auditor",
      "role": "Fresh session; explains decisions from shared memory alone."
    }
  ],
  "memory_kinds": [
    "success",
    "state",
    "failure",
    "fact",
    "decision"
  ],
  "scenes": [
    {
      "id": "solve",
      "title": "1 \u00b7 A new ticket is resolved \u2014 and remembered",
      "caption": "Triage finds no prior solution. Resolver fixes it under the coordination protocol and records solution, evidence and decision trace in shared memory.",
      "steps": [
        {
          "actor": "Triage",
          "action": "Classifies the ticket",
          "detail": "[authentication] No prior solution in shared memory. Routing to Resolver.",
          "status": "classified"
        },
        {
          "actor": "Resolver",
          "action": "Double pre-read, state note, then solves",
          "detail": "Resolved 'SSO login loop after IdP certificate rotation' on tenant:northwind/auth/sso using 'update-saml-certificate': applied the targeted change, verified with synthetic checks, and recorded the fix for reuse.",
          "status": "solved"
        },
        {
          "actor": "Shared memory",
          "action": "Success record written",
          "detail": "Record mem-0040 with summary, detail and verbatim evidence behind one pointer.",
          "status": "memory"
        }
      ],
      "memory": {
        "success": 25,
        "state": 0,
        "failure": 12,
        "fact": 0,
        "decision": 0,
        "private_drafts": 0,
        "held_drafts": 0,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 41
      },
      "metrics": {
        "context_tokens_est": 200,
        "simulated_model_calls": 2
      }
    },
    {
      "id": "reuse",
      "title": "2 \u00b7 A fresh session answers from memory",
      "caption": "A brand-new Resolver session with no local history reuses the prior solution. Zero simulated model calls; the context audit shows what was left out, nothing is truncated silently.",
      "steps": [
        {
          "actor": "Resolver (fresh session)",
          "action": "Searches shared memory first",
          "detail": "Answered from success memory: Resolved 'SSO login loop after IdP certificate rotation' on tenant:northwind/auth/sso using 'update-saml-certificate': applied the targeted change, verified with synthetic checks, and recorded the fix for reuse.",
          "status": "reused"
        },
        {
          "actor": "Shared memory",
          "action": "Prior solution cited",
          "detail": "Cited mem-0040; 0 memories left out of context, each one audited.",
          "status": "memory"
        }
      ],
      "memory": {
        "success": 25,
        "state": 0,
        "failure": 12,
        "fact": 0,
        "decision": 0,
        "private_drafts": 0,
        "held_drafts": 0,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 42
      },
      "metrics": {
        "context_tokens_est": 256,
        "simulated_model_calls": 0
      }
    },
    {
      "id": "coordination",
      "title": "3 \u00b7 Coordination: nobody steps on anybody",
      "caption": "State notes are read before executing. Waiters are blocked, notified and given a completion report; one escalates to the human, one proceeds. Dead sessions expire instead of blocking the team forever.",
      "steps": [
        {
          "actor": "Resolver",
          "action": "Writes a specific state note before starting",
          "detail": "Working on tenant:northwind/billing/invoice-template: update invoice template footer (ticket T-2001, legal footer change).",
          "status": "working"
        },
        {
          "actor": "Resolver 2",
          "action": "Blocked instead of interfering",
          "detail": "Pre-read found resolver-1's state note; attempt recorded, executing agent notified. Acquired: False.",
          "status": "blocked"
        },
        {
          "actor": "Triage",
          "action": "Blocked too \u2014 same rule for every agent",
          "detail": "No privileged role: Triage also waits. Acquired: False.",
          "status": "blocked"
        },
        {
          "actor": "Shared memory",
          "action": "Notice to the executor",
          "detail": "resolver-2 tried to work on tenant:northwind/billing/invoice-template (Replace invoice template with new branding) and is waiting for your completion report instead of interfering.",
          "status": "notice"
        },
        {
          "actor": "Shared memory",
          "action": "Notice to the executor",
          "detail": "triage-1 tried to work on tenant:northwind/billing/invoice-template (Verify invoice template renders correctly) and is waiting for your completion report instead of interfering.",
          "status": "notice"
        },
        {
          "actor": "Resolver",
          "action": "Completes and reports current state to waiters",
          "detail": "Invoice template footer updated and verified.",
          "status": "completed"
        },
        {
          "actor": "resolver-2",
          "action": "Waiter decides: escalate",
          "detail": "Planned work would overwrite tenant:northwind/billing/invoice-template, which resolver-1 just changed. Asking the human to decide.",
          "status": "escalated"
        },
        {
          "actor": "triage-1",
          "action": "Waiter decides: proceed",
          "detail": "Completion report shows no conflict with the planned work.",
          "status": "proceed"
        },
        {
          "actor": "Shared memory",
          "action": "A dead session's note expires",
          "detail": "Ghost note acquired: True; after the TTL with no heartbeat, resolver-2 acquires: True.",
          "status": "expired"
        }
      ],
      "memory": {
        "success": 25,
        "state": 0,
        "failure": 12,
        "fact": 0,
        "decision": 0,
        "private_drafts": 0,
        "held_drafts": 0,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 50
      },
      "metrics": {
        "memory_while_blocked": {
          "success": 25,
          "state": 1,
          "failure": 12,
          "fact": 0,
          "decision": 0,
          "private_drafts": 0,
          "held_drafts": 0,
          "quarantined": 0,
          "superseded": 0,
          "expired": 0,
          "total_records": 43
        }
      }
    },
    {
      "id": "failure",
      "title": "4 \u00b7 Failure memory: never fail the same way twice",
      "caption": "The first agent tries a dead end, records it once, and solves with the correct path. The next agent reads the failure record before acting and skips the wasted attempt.",
      "steps": [
        {
          "actor": "Resolver",
          "action": "Tries 'flush-all-sessions' \u2014 it fails",
          "detail": "Failure recorded as mem-0053, then solved with the correct path.",
          "status": "failure"
        },
        {
          "actor": "Resolver 2",
          "action": "Reads failure memory before acting",
          "detail": "Known failure avoided (mem-0053); solved directly with 2 simulated model calls, no wasted attempt.",
          "status": "avoided"
        }
      ],
      "memory": {
        "success": 27,
        "state": 0,
        "failure": 13,
        "fact": 0,
        "decision": 0,
        "private_drafts": 0,
        "held_drafts": 0,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 59
      },
      "metrics": {
        "first_simulated_calls": 3,
        "next_simulated_calls": 2
      }
    },
    {
      "id": "auditor",
      "title": "5 \u00b7 Auditor explains from shared memory alone",
      "caption": "A fresh Auditor session reconstructs why the decision was made, follows the pointer to the verbatim evidence, verifies its digest, and says whether the solution is safe to reuse.",
      "steps": [
        {
          "actor": "Auditor",
          "action": "Explains the past decision",
          "detail": "Decision: Resolved 'SSO login loop after IdP certificate rotation' on tenant:northwind/auth/sso using 'update-saml-certificate': applied the targeted change, verified with synthetic checks, and recorded the fix for reuse.\nMade by resolver-1 on tenant:northwind/auth/sso.\nTrust: status=active, confidence=0.88, provenance=agent:resolver-1, valid_until=None, recallable=True.\nWhy: Chose 'update-saml-certificate' after the double pre-read (state notes + failure records). Context budget: 200 tokens. Pre-read failures considered: []. Avoided failure: None. Simulated model calls: 2. Real model calls: 0.\nEvidence (pointer mem-0040, verbatim, digest verified):\nTicket T-1001 conversation (synthetic, verbatim):\nCustomer: Users are redirected in a loop after the identity provider rotated its signing certificate.\nRequested: Update SAML signing certificate and clear metadata cache.\nAgent: applied 'update-saml-certificate'; synthetic checks passed.\nCustomer: confirmed resolved.\nGaps: none found.\nReusable: yes.",
          "status": "explained"
        }
      ],
      "memory": {
        "success": 27,
        "state": 0,
        "failure": 13,
        "fact": 0,
        "decision": 0,
        "private_drafts": 0,
        "held_drafts": 0,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 59
      },
      "metrics": {
        "simulated_model_calls": 1
      }
    },
    {
      "id": "consolidation",
      "title": "6 \u00b7 Consolidation: drafts in, clean shared memory out",
      "caption": "Private raw drafts \u2014 duplicates and an unverified guess included \u2014 are mined, deduplicated and promoted only when verified. Scoped layered recall then scans a handful of records, never another client's.",
      "steps": [
        {
          "actor": "Agents",
          "action": "Leave private raw drafts during the day",
          "detail": "7 drafts, 40 shared verified memories before the pass.",
          "status": "drafts"
        },
        {
          "actor": "Consolidation",
          "action": "Mines, deduplicates, promotes verified",
          "detail": "Scanned 7, groups 6, promoted 5, duplicates merged 1, held unverified 1. Shared memory 40 \u2192 45.",
          "status": "consolidated"
        },
        {
          "actor": "Resolver",
          "action": "Scoped layered recall for a new ticket",
          "detail": "Scanned 4 candidates out of 72 records; cross-client records in context: 0; total context 306 tokens (est.).",
          "status": "recall"
        },
        {
          "actor": "Shared memory",
          "action": "Evidence preserved behind the pointer",
          "detail": "Promoted record mem-0067 keeps verbatim evidence; digest verified: True.",
          "status": "memory"
        }
      ],
      "memory": {
        "success": 29,
        "state": 0,
        "failure": 14,
        "fact": 1,
        "decision": 1,
        "private_drafts": 0,
        "held_drafts": 1,
        "quarantined": 0,
        "superseded": 0,
        "expired": 0,
        "total_records": 72
      },
      "metrics": {
        "raw_drafts": 7,
        "shared_before": 40,
        "shared_after": 45,
        "promoted": 5,
        "duplicates_merged": 1,
        "held_unverified": 1,
        "drafts_snapshot": {
          "success": 27,
          "state": 0,
          "failure": 13,
          "fact": 0,
          "decision": 0,
          "private_drafts": 7,
          "held_drafts": 0,
          "quarantined": 0,
          "superseded": 0,
          "expired": 0,
          "total_records": 66
        },
        "scoped_scanned": 4,
        "total_records": 72,
        "cross_client_in_context": 0,
        "layers": [
          {
            "name": "wake",
            "tokens": 37,
            "cap_tokens": 200,
            "scanned": 1,
            "used": true
          },
          {
            "name": "core",
            "tokens": 170,
            "cap_tokens": 2000,
            "scanned": 0,
            "used": true
          },
          {
            "name": "scoped",
            "tokens": 99,
            "cap_tokens": 1200,
            "scanned": 4,
            "used": true
          },
          {
            "name": "deep",
            "tokens": 0,
            "cap_tokens": 300,
            "scanned": 0,
            "used": false
          }
        ],
        "context_tokens_est": 306
      }
    },
    {
      "id": "trust",
      "title": "7 \u00b7 Trust: memory that knows when not to trust itself",
      "caption": "Shared memory without governance is just a faster shared mistake. A stale solution is superseded and never reused; contradictory memories are quarantined until a human picks a winner; a poisoned low-confidence draft is barred from shared memory; expired facts leave recall.",
      "steps": [
        {
          "actor": "Trust",
          "action": "Stale solution superseded, preserved for audit",
          "detail": "mem-0073 is now superseded by mem-0074 and out of recall; its evidence stays readable behind its pointer.",
          "status": "superseded"
        },
        {
          "actor": "Resolver (fresh session)",
          "action": "Reuses only the current solution",
          "detail": "Answered from success memory: SSO certificate fix: rotate to the SHA-256 signing certificate and clear the metadata cache. Cited ['mem-0074']; the superseded record mem-0073 was not reused.",
          "status": "reused"
        },
        {
          "actor": "Trust",
          "action": "Contradiction quarantined, human decision requested",
          "detail": "mem-0076 and mem-0077 contradict each other on 'billing export fix'; both are out of automatic recall and a review with both evidences side by side awaits a human.",
          "status": "quarantined"
        },
        {
          "actor": "Human",
          "action": "Picks the winner; loser becomes superseded",
          "detail": "mem-0076 is active again (confidence 0.90); mem-0077 is superseded by it. Decision recorded with provenance.",
          "status": "resolved"
        },
        {
          "actor": "Consolidation + Trust",
          "action": "Poisoned draft barred from shared memory",
          "detail": "Draft mem-0079 (confidence 0.10, provenance unverified:external-forum) was quarantined, not promoted: 1 quarantined, reused: False.",
          "status": "quarantined"
        },
        {
          "actor": "Trust",
          "action": "Expired fact leaves recall, flagged for revalidation",
          "detail": "mem-0080 status is now expired; it no longer wakes with agents or enters context.",
          "status": "expired"
        },
        {
          "actor": "Auditor",
          "action": "Explains what was used and what was ignored, and why",
          "detail": "Decision: SSO certificate fix: rotate to the SHA-256 signing certificate and clear the metadata cache.\nMade by resolver-1 on tenant:northwind/auth/sso.\nTrust: status=active, confidence=0.95, provenance=agent:resolver-1, valid_until=None, recallable=True.\nIgnored related memory mem-0073 (superseded, confidence=0.80, provenance=agent:resolver-old): superseded by mem-0074 (IdP dropped SHA-1; SHA-256 rotation replaces it); validity window ended, needs revalidation.\nEvidence (pointer mem-0074, verbatim, digest verified):\nCustomer: SSO broke after the IdP change.\nAgent: rotated to SHA-256, cleared metadata cache; login verified.\nCustomer: confirmed resolved.\nGaps: no decision trace recorded\nReusable: no, gaps must be closed first.",
          "status": "explained"
        }
      ],
      "memory": {
        "success": 33,
        "state": 0,
        "failure": 14,
        "fact": 2,
        "decision": 1,
        "private_drafts": 1,
        "held_drafts": 1,
        "quarantined": 1,
        "superseded": 2,
        "expired": 1,
        "total_records": 80
      },
      "metrics": {
        "superseded_id": "mem-0073",
        "current_id": "mem-0074",
        "reused_id": "mem-0074",
        "stale_reused": false,
        "conflicts_detected": 1,
        "quarantined_ids": [
          "mem-0076",
          "mem-0077"
        ],
        "conflict_winner_id": "mem-0076",
        "conflict_loser_status": "superseded",
        "poisoned_id": "mem-0079",
        "poisoned_status": "quarantined",
        "poisoned_promoted": false,
        "poisoned_reused": false,
        "held_quarantined": 1,
        "expired_id": "mem-0080",
        "expired_status": "expired",
        "pending_reviews": 0,
        "simulated_model_calls": 0,
        "context_tokens_est": 378
      }
    },
    {
      "id": "benchmark",
      "title": "8 \u00b7 The numbers: tokens, reuse, errors, leakage",
      "caption": "Same ticket, three context strategies \u2014 then a reproducible 96-ticket benchmark with an ablation study: switch one layer off at a time and measure what it was contributing. A trust suite injects stale, expired, poisoned and contradictory memories and measures improper reuse with governance on vs. off.",
      "steps": [
        {
          "actor": "Benchmark",
          "action": "Context strategies compared",
          "detail": "No memory: 171 tokens (est.), 3 simulated calls, 10/10 error repeats; Full dump: 11381 tokens (est.), 2 simulated calls, 0/10 error repeats; Budgeted (Handoff): 370 tokens (est.), 1 simulated calls, 0/10 error repeats",
          "status": "metrics"
        }
      ],
      "memory": {
        "success": 33,
        "state": 0,
        "failure": 14,
        "fact": 2,
        "decision": 1,
        "private_drafts": 1,
        "held_drafts": 1,
        "quarantined": 1,
        "superseded": 2,
        "expired": 1,
        "total_records": 80
      },
      "metrics": {
        "token_scenarios": [
          {
            "scenario": "No memory",
            "context_tokens_est": 171,
            "simulated_model_calls": 3,
            "simulated_time_s": 2.55,
            "error_repeats": 10,
            "error_repeat_rate": 1.0
          },
          {
            "scenario": "Full dump",
            "context_tokens_est": 11381,
            "simulated_model_calls": 2,
            "simulated_time_s": 1.7,
            "error_repeats": 0,
            "error_repeat_rate": 0.0
          },
          {
            "scenario": "Budgeted (Handoff)",
            "context_tokens_est": 370,
            "simulated_model_calls": 1,
            "simulated_time_s": 0.85,
            "error_repeats": 0,
            "error_repeat_rate": 0.0
          }
        ]
      }
    },
    {
      "id": "live-meko",
      "title": "9 \u00b7 Live on Meko: same agents, real datapack",
      "caption": "Measured run on the handoff-contextcon Meko datapack: success/failure promoted to shared knowledge, state notes private, fresh sessions reuse and audit from Meko recall alone. Real Meko memory IDs below; full evidence in benchmark/live_meko_results.json.",
      "steps": [
        {
          "actor": "Triage",
          "action": "New ticket, Meko recall empty",
          "detail": "[authentication] No prior solution in shared memory. Routing to Resolver.",
          "status": "classified"
        },
        {
          "actor": "Resolver",
          "action": "Solves; success promoted to shared knowledge",
          "detail": "Meko memory d90e033f-be90-44c0-8c9f-9644f86149ae (Handoff mem-0006); failure 64a238af-ca6d-4f42-948f-ada562864986 also promoted; state note stayed private.",
          "status": "solved"
        },
        {
          "actor": "Resolver (fresh session)",
          "action": "Reuses from Meko shared knowledge",
          "detail": "Status reused, solver calls 0, cites ['mem-0006'].",
          "status": "reused"
        },
        {
          "actor": "Resolver (fresh session)",
          "action": "Avoids the recorded failure",
          "detail": "Avoided failure mem-0005 recalled from Meko on a different ticket.",
          "status": "memory"
        },
        {
          "actor": "Auditor (fresh session)",
          "action": "Explains from Meko records alone",
          "detail": "Gaps none: True; evidence digest verified: True; artifact sha256 cf0bb3be04ece530\u2026 read back byte-exact.",
          "status": "explained"
        }
      ],
      "memory": {
        "success": 33,
        "state": 0,
        "failure": 14,
        "fact": 2,
        "decision": 1,
        "private_drafts": 1,
        "held_drafts": 1,
        "quarantined": 1,
        "superseded": 2,
        "expired": 1,
        "total_records": 80
      },
      "metrics": {
        "datapack_counts_before": {
          "memory_count": 1,
          "knowledge_count": 2,
          "collective_memory_count": 2,
          "learnings_count": 1
        },
        "datapack_counts_after": {
          "memory_count": 10,
          "knowledge_count": 5,
          "collective_memory_count": 5,
          "learnings_count": 10
        },
        "conversations": 5
      }
    }
  ],
  "benchmark": {
    "seed": 42,
    "tickets_per_config": 96,
    "clients": [
      "northwind",
      "globex",
      "initech",
      "umbrella"
    ],
    "problems": 12,
    "token_estimator": "ceil(characters / 4), estimated",
    "simulated_calls": {
      "reuse": 0,
      "solve": 2,
      "solve_after_failure": 3,
      "no_memory": 3,
      "full_dump": 2
    },
    "simulated_seconds_per_call": 0.85,
    "notes": "Synthetic deterministic workload. Solver is the deterministic stand-in; model calls/time simulated; tokens estimated. Memory behaviour (scoped search, layered recall, reuse, failure avoidance, consolidation, leakage) is measured through the real code paths.",
    "rows": [
      {
        "config": "no_memory",
        "label": "No memory",
        "group": "scenario",
        "tickets": 96,
        "avg_tokens_est": 182.3,
        "total_tokens_est": 17503,
        "avg_simulated_calls": 3.0,
        "simulated_time_s_per_ticket": 2.55,
        "reuse_rate": 0.0,
        "reused": 0,
        "error_repeat_rate": 1.0,
        "error_repeats": 96,
        "avg_records_scanned": 0.0,
        "cross_client_leaked": 0
      },
      {
        "config": "full_dump",
        "label": "Full dump",
        "group": "scenario",
        "tickets": 96,
        "avg_tokens_est": 20658.3,
        "total_tokens_est": 1983199,
        "avg_simulated_calls": 2.0,
        "simulated_time_s_per_ticket": 1.7,
        "reuse_rate": 1.0,
        "reused": 96,
        "error_repeat_rate": 0.0,
        "error_repeats": 0,
        "avg_records_scanned": 116.0,
        "cross_client_leaked": 9594
      },
      {
        "config": "handoff",
        "label": "Handoff (full)",
        "group": "scenario",
        "tickets": 96,
        "avg_tokens_est": 255.8,
        "total_tokens_est": 24561,
        "avg_simulated_calls": 0.53,
        "simulated_time_s_per_ticket": 0.45,
        "reuse_rate": 0.781,
        "reused": 75,
        "error_repeat_rate": 0.094,
        "error_repeats": 9,
        "avg_records_scanned": 5.4,
        "cross_client_leaked": 0
      },
      {
        "config": "no_success_memory",
        "label": "\u2212 success memory",
        "group": "ablation",
        "tickets": 96,
        "avg_tokens_est": 245.3,
        "total_tokens_est": 23548,
        "avg_simulated_calls": 2.09,
        "simulated_time_s_per_ticket": 1.78,
        "reuse_rate": 0.0,
        "reused": 0,
        "error_repeat_rate": 0.094,
        "error_repeats": 9,
        "avg_records_scanned": 5.2,
        "cross_client_leaked": 0
      },
      {
        "config": "no_failure_memory",
        "label": "\u2212 failure memory",
        "group": "ablation",
        "tickets": 96,
        "avg_tokens_est": 252.5,
        "total_tokens_est": 24238,
        "avg_simulated_calls": 0.66,
        "simulated_time_s_per_ticket": 0.56,
        "reuse_rate": 0.781,
        "reused": 75,
        "error_repeat_rate": 0.219,
        "error_repeats": 21,
        "avg_records_scanned": 5.1,
        "cross_client_leaked": 0
      },
      {
        "config": "no_scope",
        "label": "\u2212 scope",
        "group": "ablation",
        "tickets": 96,
        "avg_tokens_est": 412.4,
        "total_tokens_est": 39594,
        "avg_simulated_calls": 0.0,
        "simulated_time_s_per_ticket": 0.0,
        "reuse_rate": 1.0,
        "reused": 96,
        "error_repeat_rate": 0.0,
        "error_repeats": 0,
        "avg_records_scanned": 120.0,
        "cross_client_leaked": 546
      },
      {
        "config": "no_budget",
        "label": "\u2212 layered budget",
        "group": "ablation",
        "tickets": 96,
        "avg_tokens_est": 21763.4,
        "total_tokens_est": 2089283,
        "avg_simulated_calls": 0.53,
        "simulated_time_s_per_ticket": 0.45,
        "reuse_rate": 0.781,
        "reused": 75,
        "error_repeat_rate": 0.094,
        "error_repeats": 9,
        "avg_records_scanned": 137.3,
        "cross_client_leaked": 0
      },
      {
        "config": "no_consolidation",
        "label": "\u2212 consolidation",
        "group": "ablation",
        "tickets": 96,
        "avg_tokens_est": 251.1,
        "total_tokens_est": 24103,
        "avg_simulated_calls": 0.9,
        "simulated_time_s_per_ticket": 0.76,
        "reuse_rate": 0.656,
        "reused": 63,
        "error_repeat_rate": 0.208,
        "error_repeats": 20,
        "avg_records_scanned": 6.8,
        "cross_client_leaked": 0
      }
    ],
    "trust": {
      "seed": 42,
      "cases": [
        "stale",
        "expired",
        "poisoned",
        "conflict"
      ],
      "tickets_per_config": 48,
      "notes": "Injected stale (superseded), expired, poisoned (low-confidence, unverified source) and contradictory memories; the hazardous record is deliberately more keyword-relevant than the correct one. Improper reuse = reusing a stale/expired/poisoned/conflicted memory. Tokens estimated, model calls simulated.",
      "rows": [
        {
          "config": "trust_on",
          "label": "Handoff (trust on)",
          "group": "trust",
          "tickets": 48,
          "avg_tokens_est": 201.3,
          "avg_simulated_calls": 0.5,
          "reuse_rate": 0.75,
          "correct_reuse_rate": 0.75,
          "improper_reuse_rate": 0.0,
          "improper_reused": 0,
          "conflicts_detected": 12,
          "quarantined": 24,
          "expired": 12,
          "avg_records_scanned": 3.4,
          "cross_client_leaked": 0,
          "by_case": {
            "stale": {
              "tickets": 12,
              "improper_reused": 0,
              "correct_reused": 12
            },
            "expired": {
              "tickets": 12,
              "improper_reused": 0,
              "correct_reused": 12
            },
            "poisoned": {
              "tickets": 12,
              "improper_reused": 0,
              "correct_reused": 12
            },
            "conflict": {
              "tickets": 12,
              "improper_reused": 0,
              "correct_reused": 0
            }
          }
        },
        {
          "config": "no_trust_layer",
          "label": "\u2212 trust layer",
          "group": "trust",
          "tickets": 48,
          "avg_tokens_est": 237.4,
          "avg_simulated_calls": 0.0,
          "reuse_rate": 1.0,
          "correct_reuse_rate": 0.0,
          "improper_reuse_rate": 1.0,
          "improper_reused": 48,
          "conflicts_detected": 0,
          "quarantined": 0,
          "expired": 0,
          "avg_records_scanned": 2.2,
          "cross_client_leaked": 0,
          "by_case": {
            "stale": {
              "tickets": 12,
              "improper_reused": 12,
              "correct_reused": 0
            },
            "expired": {
              "tickets": 12,
              "improper_reused": 12,
              "correct_reused": 0
            },
            "poisoned": {
              "tickets": 12,
              "improper_reused": 12,
              "correct_reused": 0
            },
            "conflict": {
              "tickets": 12,
              "improper_reused": 12,
              "correct_reused": 0
            }
          }
        }
      ]
    }
  }
};
