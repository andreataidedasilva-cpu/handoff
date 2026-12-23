# Handoff

**Agents that remember, coordinate, and never solve it twice.**

Handoff is a multi-agent support system built on shared memory. A team of
agents works the same queue, and everything one agent learns becomes
available to every other agent — including agents in brand-new sessions with
no local history.

Most multi-agent systems share memory. Handoff adds the layers that make
shared memory safe, governed and affordable in production:

- **Coordination** — memory becomes governance. Agents declare what they are
  about to touch, read each other's state before executing, wait instead of
  interfering, and escalate to a human when a requested change would alter
  what a teammate just changed.
- **Scoped, layered recall under a context budget** — remember everything,
  carry only what is needed. Every record is scoped by client/project and
  topic; search filters by scope before relevance, and agents wake with a
  tiny layer of critical facts, recall their scope on demand, and search
  deeper only when needed — never into another client's memory.
- **Consolidation** — agents leave private drafts during the day; a
  scheduled pass mines them, deduplicates, and promotes only the verified
  into shared memory. An unverified guess never becomes team truth.
- **Trust governance** — shared memory without governance is just a
  faster shared mistake. Every record carries provenance, confidence and
  a validity window; stale solutions are superseded (never reused),
  contradictory memories are quarantined until a human picks a winner,
  and poisoned low-confidence records are barred from shared memory.

Built for ContextCon (Meko by YugabyteDB). All demo data is synthetic.

## Live demo

**https://andreataidedasilva-cpu.github.io/handoff/** — the hosted
visual demo (GitHub Pages). It also runs offline from `demo/index.html`
(see *Visual demo* below); it is plain HTML/CSS/JS with relative paths
and no network.

Publishing it with GitHub Pages (maintainer steps): `demo/` is the
single source of truth; `docs/` is a synced copy, because Pages serves
only `/` or `/docs` from a branch. After regenerating demo data, run
`make sync-demo`, commit, then in the GitHub repository go to
**Settings → Pages → Build and deployment → Deploy from a branch**,
select the `main` branch and the `/docs` folder, and save. The demo
will be served at `https://<owner>.github.io/<repo>/`. Never edit
`docs/` by hand.

## The shared memories

| Memory | Question it answers | Failure it prevents |
| --- | --- | --- |
| **Success** | "Has anyone solved this before?" | Solving the same problem twice |
| **State / coordination** | "Who is touching what, right now?" | Agents stepping on each other |
| **Failure** | "What already went wrong, and what is the correct path?" | Failing the same way twice |
| **Fact** | "What is verifiably true about this client/topic?" | Re-asking, or assuming |
| **Decision** | "What was decided, and why?" | Re-litigating settled choices |

Every record is structured and scoped (client/project + topic, derived from
its resource, e.g. `tenant:northwind/auth/sso` → `northwind` / `auth`). It
separates three layers of text: a distilled **summary** that may enter an
agent's context, the full **detail** behind a pointer, and the **verbatim
evidence** — the original ticket conversation or work trail — preserved
intact behind the same pointer, with a SHA-256 digest so the Auditor can
prove it was never rewritten. Private raw drafts (`raw_note`) are a
separate, invisible-to-search state until consolidation promotes them.
Every record also carries trust metadata — provenance, a confidence
score, a temporal validity window and a lifecycle status — described
under *Trust governance* below.

## Architecture

```text
                    ┌────────────────────────────────────┐
   Ticket ────────► │ Triage ──► Resolver ──► Auditor    │
                    │    \          |           /        │
                    │     \         |          /         │
                    │  mandatory double pre-read:        │
                    │  state notes + failure records     │
                    └──────────────┬─────────────────────┘
                                   │
                    ┌──────────────▼─────────────────────┐
                    │     Layered recall + budget        │
                    │  wake (critical facts, tiny cap)   │
                    │  fixed core per role               │
                    │  scoped recall, then deep if needed│
                    │  summary + pointer, audited layers │
                    └──────────────┬─────────────────────┘
                                   │
                    ┌──────────────▼─────────────────────┐
                    │         MemoryStore protocol       │
                    │  scoped success/state/failure/     │
                    │  fact/decision · traces · audits   │
                    │  private drafts → consolidation →  │
                    │  verified shared memory only       │
                    │  trust gate: active + in-window +  │
                    │  confident, else quarantined       │
                    └───────┬──────────────────┬─────────┘
                            │                  │
                 Local store (v1,        Meko adapter
                 in-memory / JSON,       (live datapack,
                 scope index)            REST + MCP)
```

### Agents

- **Triage** classifies the ticket, searches shared memory first, and
  answers instantly when a prior solution matches.
- **Resolver** solves new tickets under the full coordination protocol and
  records the solution, evidence and decision trace for reuse.
- **Auditor** starts as a fresh session with no local history and explains,
  from shared memory alone, why a decision was made, what gaps exist, and
  whether the solution is safe to reuse. When context is missing, the
  system says what is missing instead of inventing it.

### Symmetric coordination protocol

The same rules apply to every agent. There is no privileged or read-only
role; everyone reads, everyone registers, everyone blocks and releases
through the same protocol.

1. **Mandatory double pre-read.** Before executing anything, an agent reads
   the active state notes and the relevant failure records.
2. **Specific state note.** If the resource is free, the agent writes what
   it is doing, exactly which resource it is touching, and why — before
   starting. Writing the note alone is not enough; step 1 makes it work.
3. **Blocked, not interfering.** If another agent is already working on an
   overlapping resource, the agent waits. The blocked attempt is recorded
   and the executing agent is notified that someone is waiting.
4. **Completion report.** On completion, the agent releases its note and
   notifies every waiter with a current-state report: what changed and what
   was released.
5. **Waiter decides.** Each waiter proceeds if the planned work no longer
   conflicts, or escalates to the human when the requested change would
   alter what was just changed. That choice belongs to the human.
6. **Expiry and heartbeat.** Notes carry a TTL. A heartbeat keeps a live
   session's note alive; a dead session's note lapses instead of blocking
   the team forever.

### Scoped memory and layered recall

Search filters by scope **before** relevance, through a scope index: a
query for `northwind/auth` scores only that bucket, so another client's
memory is never swept and never leaks into context. Reuse and failure
pre-reads are scoped the same way.

Recall is layered, each layer with its own hard token cap:

1. **Wake layer** (always present, tiny — Resolver cap 200 tokens, Triage
   120, Auditor 160): agent identity, its scope, and the critical verified
   facts for that scope. This is the only memory an agent wakes up with.
2. **Fixed core:** role card, protocol rules, current-state summary and
   the ticket, under a per-role cap (Resolver 2,000; Triage 800; Auditor
   1,000 — role-minimum context).
3. **Scoped recall** (on demand): success/failure/fact/decision memories
   from the ticket's own scope, bounded by top-k, a token cap and a
   relevance floor.
4. **Deep recall** (only when scoped recall finds nothing strong): the
   rest of the same client/project across topics, under a smaller cap.
   Deep recall never crosses into another client/project.

Retrieved memories enter as distilled summaries plus pointers; detail and
verbatim evidence stay behind the pointer. **No silent truncation:** every
context package writes an audit record of what entered each layer, what it
cost in tokens, how many records were scanned, and what was left out and
why.

Token counting is a documented approximation (`ceil(characters / 4)`, see
`handoff/context.py`) so the prototype needs no tokenizer dependency.
Reported token numbers are estimates.

### Consolidation pass

During the day, agents leave **private raw drafts** — candidate solutions,
failures, facts and decisions mined from ticket conversations. A draft is
not team truth. The consolidation pass (`handoff/consolidate.py`), run
manually or scheduled nightly, governs the promotion:

1. **Mine** private drafts not yet consolidated.
2. **Extract** each draft's kind deterministically (explicit
   `proposed_kind`, else keyword rules — no LLM in this version, labelled
   as such in the report).
3. **Deduplicate** drafts that say the same thing in the same scope
   (kind + client/project + topic + normalized subject). Duplicates are
   merged with full provenance, never deleted; their evidence stays
   reachable. A draft matching existing shared memory merges into it
   instead of creating a second copy.
4. **Promote only the verified.** A group becomes shared memory only if at
   least one draft in it is verified. Unverified drafts are held back with
   the reason recorded and remain invisible to search and context.
5. **Refresh summaries and rebuild the scope index.** Evidence is never
   rewritten; the promoted record carries the verified source's verbatim
   evidence, digest-checked. Re-running the pass is idempotent.

### Trust governance

Memory that cannot doubt itself eventually poisons the team. Every
record carries **provenance** (who or what produced it; the verbatim
evidence sits behind its pointer), a **confidence** score (0–1), a
**validity window** (`valid_from`/`valid_until`, or a TTL) and a
**status**: `active`, `superseded`, `quarantined` or `expired`. Only
active, in-window records at or above the confidence threshold (0.5)
may enter context or be reused. Everything else is preserved for audit
and named — with its reasons — in the context audit and the Auditor's
explanation, never silently injected.

- **Supersede, never overwrite.** A newer solution or fact in the same
  scope and subject replaces the older one: the old record becomes
  `superseded` with a `superseded_by` pointer and reason, stays readable
  for audit, and is never recalled again.
- **Expire loudly.** Past its validity window, a record leaves recall
  (including the wake layer) and is flagged for revalidation instead of
  being reused stale.
- **Quarantine conflicts.** Two active, contradictory memories for the
  same scope and subject are both quarantined — out of automatic recall
  — and a `trust_review` record asks a human to decide, with both
  evidences side by side. A poisoned or expired record never drags the
  correct one into quarantine with it.
- **Quarantine poison.** Records from unverified sources or below the
  confidence threshold are never promoted by consolidation and never
  reused, however keyword-relevant they are.
- **Human gate.** `TrustManager.approve` promotes a record and raises
  its confidence; `reject` quarantines it for good; `resolve_conflict`
  activates the winner and supersedes the loser. Every decision is
  logged in the record's trust history with its provenance.
- **Reuse feedback.** Successful reuse raises confidence; failed reuse
  lowers it, and a record that falls below the threshold quarantines
  itself pending human review.
- **Auditor explains trust.** For any decision it reports which memory
  was used (status, confidence, provenance, validity), which related
  memories were ignored, and exactly why.

## Run it

Requires Python 3.10+. No dependencies.

```bash
python3 -m handoff.demo          # end-to-end demo, eight scenes (offline)
python3 -m handoff.consolidate   # consolidation pass on synthetic drafts
python3 -m handoff.benchmark     # benchmark + ablation, saves JSON/CSV
python3 -m handoff.export_demo   # regenerate the visual demo's data
python3 -m unittest discover -s tests -v
```

### Visual demo (offline, no server required)

Open `demo/index.html` directly in a browser, or serve it locally:

```bash
python3 -m http.server --directory demo
# then visit http://localhost:8000
```

The page plays nine scenes (eight offline plus the measured live-Meko run) step by step (agents, shared memory
growing by kind, coordination blocking/escalation, reuse, failure
prevention, consolidation, trust governance) and charts the token
scenarios, benchmark, ablation and trust suite. Every number on the page comes from `demo/data.json`, generated
by `python3 -m handoff.export_demo` from real prototype executions —
nothing is hard-coded in the HTML. Plain HTML/CSS/JS, no CDN, no network.

Consolidating a local JSON store file — the shape a nightly cron job uses:

```bash
python3 -m handoff.consolidate --input memory.json --output memory.json
# 0 3 * * *  cd /path/to/handoff && python3 -m handoff.consolidate \
#     --input memory.json --output memory.json
```

The demo shows, in order: a new ticket resolved and remembered; a variant
ticket answered from success memory by a fresh agent with zero simulated
model calls; conflicting simultaneous work where one waiter escalates and
another proceeds; a dead session's note expiring; a failed approach
recorded once and then avoided; an Auditor explaining a past decision from
shared memory alone, verbatim evidence included; the context-budget
comparison below; and a consolidation pass cleaning raw drafts into shared
memory, followed by scoped layered recall with per-layer token costs;
and trust governance: a stale solution superseded and not reused,
contradictory memories quarantined until a human picks a winner, a
poisoned draft barred from shared memory, and an expired fact leaving
recall.

## Metrics (actual demo run)

Same repeated ticket, three context strategies. Token counts are estimates
from the documented estimator over the demo's synthetic memory (36 seeded
historical records plus the demo's own). Model calls and model time are
**simulated** with stated assumptions: no memory diagnoses from scratch
(3 calls) and repeats the known failing approach; a full dump sifts
everything (2 calls); budgeted retrieval reuses the prior solution and
verifies it (1 call). Error repeats are counted over 10 repetitions of a
ticket whose proposed approach is a known failure.

| Scenario | Context tokens (est.) | Model calls (sim.) | Time, s (sim.) | Error repeats |
| --- | ---: | ---: | ---: | ---: |
| No memory | 171 | 3 | 2.55 | 10/10 |
| Full dump | 11,075 | 2 | 1.70 | 0/10 |
| **Budgeted layered recall (Handoff)** | **242** | **1** | **0.85** | **0/10** |

Budgeted layered recall carries about **98% fewer tokens than a full
dump** while keeping the failure-avoidance benefit, and the variant-ticket
scene answers from success memory with **0 simulated model calls**. No
memory is cheapest in tokens and most expensive everywhere else: more
calls, more time, and it repeats the known error every time.

### Consolidation and scoped recall (actual demo run, scene 7)

Seven private raw drafts — a verified fix recorded twice, an unverified
guess, a failure, a critical fact, a decision, and the same fix for a
different client — consolidated against the demo's memory (73 records
total at that point):

| Measure | Result |
| --- | ---: |
| Raw drafts scanned | 7 |
| Groups after dedupe | 6 |
| Promoted to shared memory | 5 |
| Duplicates merged | 1 |
| Held back (unverified) | 1 |
| Shared verified memories | 40 → 45 |
| Scoped recall candidates scanned | 4 of 73 records |
| Cross-client records in context | 0 |
| Wake layer tokens (cap 200) | 37 |
| Scoped layer tokens (cap 1,200) | 99 |
| Deep layer | not used (scoped recall sufficed) |
| Total context tokens (est.) | 306 |
| Promoted evidence digest | verified |

The unverified guess stayed private and invisible to search; the other
client's identical fix promoted into its own scope and never entered the
`northwind/auth` context.

### Benchmark and ablation (actual run, seed 42)

`python3 -m handoff.benchmark` replays 96 deterministic synthetic
tickets (4 clients × 12 problem types, each ticket proposing its
problem's known failing approach) under each configuration, and saves
`benchmark/results.json` / `benchmark/results.csv`. Starting memory
covers the client×problem grid in four ways — shared success+failure,
failure only, verified private drafts only, and nothing known — so every
layer has something measurable to contribute. Tokens are estimated,
model calls simulated (reuse 0, solve 2, solve after a failing attempt 3,
no memory 3, full dump 2); reuse, error repeats, scanned records and
cross-client leakage are measured through the real code paths.

| Scenario | Tokens/ticket (est.) | Calls/ticket (sim.) | Reuse | Error repeat | Scanned | Leaked |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No memory | 182.3 | 3.00 | 0.0% | 100.0% | 0.0 | 0 |
| Full dump | 20,658.3 | 2.00 | 100.0% | 0.0% | 116.0 | 9,594 |
| **Handoff (full)** | **255.8** | **0.53** | **78.1%** | **9.4%** | **5.4** | **0** |

Ablation — Handoff with exactly one layer switched off:

| Ablation | Tokens/ticket (est.) | Calls/ticket (sim.) | Reuse | Error repeat | Scanned | Leaked |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| − success memory | 245.3 | 2.09 | 0.0% | 9.4% | 5.2 | 0 |
| − failure memory | 252.5 | 0.66 | 78.1% | 21.9% | 5.1 | 0 |
| − scope | 412.4 | 0.00 | 100.0% | 0.0% | 120.0 | 546 |
| − layered budget | 21,763.4 | 0.53 | 78.1% | 9.4% | 137.3 | 0 |
| − consolidation | 251.1 | 0.90 | 65.6% | 20.8% | 6.8 | 0 |

Reading the ablation honestly: success memory is what makes reuse (and
the call savings) happen; failure memory more than halves error repeats;
scope is what keeps other clients' records out of context — without it,
reuse even looks better (100%) because agents reuse *another client's*
solution, which is exactly the leak the 546 count exposes; the layered
budget is the difference between ~256 and ~21,763 tokens per ticket;
consolidation turns verified drafts into team knowledge, lifting reuse
from 65.6% to 78.1% and cutting error repeats from 20.8% to 9.4%. The
remaining 9.4% error repeats under full Handoff are first encounters:
problems no agent had ever hit before, recorded so the next agent is
protected. No memory is cheapest in tokens and worst everywhere else.

### Trust suite (actual run, seed 42)

`python3 -m handoff.benchmark` also injects 48 trust hazards — 12 each
of stale (superseded), expired, poisoned (confidence 0.10, unverified
source) and contradictory memories — where the hazardous record is
deliberately *more* keyword-relevant than the correct one, and compares
the full system against itself with the trust layer switched off
(untrusted records recallable again). Improper reuse means reusing a
stale, expired, poisoned or conflicted memory.

| Configuration | Tokens/ticket (est.) | Calls/ticket (sim.) | Reuse | Correct reuse | Improper reuse | Conflicts detected | Leaked |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Handoff (trust on)** | **201.3** | **0.50** | **75.0%** | **75.0%** | **0.0%** | **12** | **0** |
| − trust layer | 237.4 | 0.00 | 100.0% | 0.0% | 100.0% | 0 | 0 |

Without governance, reuse looks perfect — and every single reuse is the
hazardous memory. With governance, the correct solution is reused in
the stale/expired/poisoned cases, the 12 contradictions are quarantined
for a human instead of being reused by coin flip (the remaining 25% of
tickets are solved fresh, hence 0.50 simulated calls), and improper
reuse is zero with zero cross-client leakage. The existing scenario and
ablation numbers above are unchanged by the trust layer.

## Meko integration status

Handoff is designed around Meko as its shared-memory layer, behind a
clean `MemoryStore` protocol. The local store proves the protocol,
scoped layered recall, consolidation and trust governance offline; the
live adapter (`handoff/meko.py`, v0.5.0) runs the same protocol against
a real Meko datapack.

**Verified live (2026-12-19, dedicated datapack `handoff-contextcon`,
synthetic data only)**

- Datapack creation over REST (`POST /datapacks`, 201) and read-back with
  memory/collective counts.
- `memory_add` over the hosted MCP server for the three memory kinds
  (success, failure, state/coordination), each carrying the full
  structured Handoff record serialized as JSON inside the memory text,
  with kind/scope duplicated into native memory metadata.
- Promotion of the success and failure records into shared knowledge
  (`POST /promote-memories`); the state note stayed a private memory,
  readable cross-agent. Counts verified: 1 private, 2 collective.
- Recall round-trip: promoted records return through
  `knowledgebase_search` and `memory_get_all(promoted=True)`; the private
  state note returns through `memory_search` / `context_search`. Adapter
  `search` merges both sources and applies kind/scope/trust filters
  client-side before relevance.
- Artifact store/read (`POST`/`GET /datapacks/{id}/artifacts`): a
  context-audit JSON stored content-addressed by SHA-256 and read back
  byte-exact, digest verified.
- Adapter `list` / `get` / `search` / `get_evidence` exercised against
  the live datapack; evidence digest intact after the round-trip.

**Run against your own datapack**

```bash
export MEKO_API_KEY=...        # from the Meko portal, Settings > API Keys
export MEKO_DATAPACK_ID=...    # your datapack's id
python3 -m handoff.meko health
python3 -m handoff.meko describe
python3 -m handoff.meko list
python3 -m handoff.meko search "SSO redirect loop"
```

The key is read from the environment only — never hard-coded, never
committed. Authentication is `Authorization: Bearer <key>` plus a
mandatory `User-Agent`; memory add/search go through the hosted MCP
server (`https://mcp.mekodata.ai/mcp`), datapack/promote/artifact calls
through REST (`https://api.mekodata.ai/api/v1`).

**Honest limits**

- Meko memories are free text plus a metadata JSON string; kinds, scope,
  trust status and verbatim evidence have no native schema there, so the
  structured record is serialized inside the memory text and parsed back
  on read. Scope and trust filtering happen client-side after retrieval.
- Promotion is one-way: a promoted record leaves the private store and
  is found through knowledge search, not memory search.
- Every MCP memory tool needs a `conversation_id` for trace nesting;
  the adapter creates one conversation per store instance.
- The default solver is the deterministic stand-in with simulated model
  calls/time, and benchmark token counts are estimates. A separate
  opt-in real-LLM check (below) measures the same claim with a live
  model and API-reported usage.

## Project layout

```text
handoff/
  models.py        tickets, scoped records, verbatim evidence + digests
  store.py         MemoryStore protocol + local store with scope index
  coordination.py  symmetric coordination protocol
  context.py       layered recall, context budget and context audits
  consolidate.py   consolidation pass (mine, dedupe, verified promotion)
  trust.py         trust governance: supersede, expire, quarantine,
                   human gate, reuse feedback, audit explanations
  agents.py        Triage, Resolver, Auditor
  meko.py          live Meko adapter (REST + hosted MCP) + operator CLI
  llm.py           optional real-LLM solver (DeepSeek, env key only)
  llm_benchmark.py new-vs-repeat experiment with API-reported usage
  demo.py          eight-scene end-to-end demo (offline)
  live_demo.py     same agents on a live Meko datapack (real IDs)
  benchmark.py     reproducible benchmark + ablation (JSON/CSV output)
  export_demo.py   runs the prototype, exports demo/data.json + data.js
demo/
  index.html       visual demo (plain HTML/CSS/JS, offline, no CDN)
  data.json        events/metrics generated from real executions
  data.js          same data as window.HANDOFF_DEMO (file:// friendly)
docs/              synced copy of demo/ for GitHub Pages (make sync-demo)
benchmark/
  results.json     latest benchmark + ablation run
  results.csv      same, as CSV
  real_llm_results.json  measured real-LLM check (see below)
  live_meko_results.json measured live-Meko run (see below)
tests/             unittest suite: protocol, agents, budget, v1 memory,
                   benchmark/ablation, demo export, trust governance,
                   Meko adapter and LLM solver (fake transports, no network)
```

## Real-LLM check (measured 2026-12-20)

The benchmark above is simulated and labelled as such. Separately, the
core claim was measured with a live model: an opt-in DeepSeek solver
(`handoff/llm.py`) behind the Resolver, deterministic solver still the
default. Six synthetic problems, each solved once by a fresh Resolver
and then given again to another fresh Resolver:

- New tickets: **6/6 solved, 1 real model call each**
  (`deepseek-flash`, thinking mode disabled, temperature 0).
- Repeat tickets: **6/6 reused from shared success memory, 0 calls**.
- API-reported usage: **1,789 prompt + 763 completion = 2,552 tokens**
  total, average **425 tokens per new ticket**; repeats cost 0.
- Cost: **under US$0.01** (account balance unchanged at cent precision).
- Disclosure: one extra failed call preceded the recorded run — with
  thinking mode on, the model burned the 300-token output cap on
  reasoning and returned empty content. Thinking is now disabled in
  code and covered by a test. Total real calls including that attempt: 7.

Full per-ticket rows: `benchmark/real_llm_results.json`. Reproduce with
your own key (never commit or paste it anywhere):

```bash
# Offline smoke test (fake transport, no network, no cost):
python3 -m handoff.llm_benchmark --fake --pairs 3

# Real run: create a dedicated key at platform.deepseek.com, then
# export it in your shell only:
export DEEPSEEK_API_KEY=...   # your own key
python3 -m handoff.llm_benchmark --pairs 6
```

Hard caps in code: at most 12 pairs (12 real calls), 300 output tokens
per call. Without a key the program stops and makes no call.

## Live Meko demo (measured 2026-12-23)

The same Triage/Resolver/Auditor agents also run end to end on a real
Meko datapack (`handoff-contextcon`, id
`d82091d9-6b4d-47f6-8322-25a82055545b`), each phase in a fresh session
so reuse and audit provably come from Meko recall. Measured run
`20261223171629` (synthetic tickets, unique per-run tenant scope;
deterministic solver, simulated calls labelled):

- Triage: no prior solution in Meko recall, routed to Resolver.
- Resolver solved; success memory
  `d90e033f-be90-44c0-8c9f-9644f86149ae`
  and failure memory
  `64a238af-ca6d-4f42-948f-ada562864986`
  promoted to Meko shared knowledge; state notes stayed private.
- Fresh Resolver reused the solution from Meko shared knowledge with
  **0 solver calls**; another fresh Resolver avoided the recorded
  failure on a different ticket.
- Fresh Auditor explained the decision from Meko records alone, no
  gaps, evidence digest verified.
- Datapack counts: knowledge 2
  -> 5, private memories
  1 ->
  10; evidence artifact
  `live-meko-run-20261223171629.json` sha256
  `cf0bb3be04ece5304ee9cda3ef50d258d9bff65a904c927123eb971553630e57` read back byte-exact.
- 5 MCP conversations, 12
  records in the run scope. Full evidence:
  `benchmark/live_meko_results.json`; scene 9 of the visual demo is
  exported from it.

Reproduce with your own Meko account/datapack (key via environment
only, never commit it):

```bash
export MEKO_API_KEY=<your key>
export MEKO_DATAPACK_ID=<your datapack id>
python3 -m handoff.live_demo --out benchmark/live_meko_results.json
python3 -m handoff.export_demo   # refresh visual demo scene 9
```


## Roadmap

1. Cross-client generalized learning without leakage.

## License

Apache License 2.0. See [LICENSE](LICENSE).
