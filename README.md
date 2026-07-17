# GAR — Guided Agentic Retrieval for Literature Survey

[![CI](https://github.com/norkdev/gar/actions/workflows/ci.yml/badge.svg)](https://github.com/norkdev/gar/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<p align="center">
  <img src="gar.png" alt="GAR mascot — a gar fish" width="240">
</p>

Surveys arXiv against your private Markdown idea notes. Every step is
audited; humans gate access, source selection, and the final report.

---

A small, runnable codebase that helps a researcher or engineer survey
published literature against their own in-progress idea — and stops there.
The agent surfaces the closest related work with citations the user can
inspect. It does **not** decide whether the idea is novel or its
contribution genuine. That judgement depends on what the literature
actually shows and on how the user scopes their own contribution; the
human keeps it.

The system is dynamic — the LLM plans tool use, calls retrieval, reasons
over results, decides whether to keep going — but every link in that chain
runs under a **governance layer** that the implementation makes visible. The
codebase is structured so a reader can find and reason about each governance
mechanism on its own. "Guided" sits at the surface because the agent is
not fully autonomous; "governance" describes how that guidance is enforced
inside.

<p align="center">
  <img src="docs/gar_in_action.gif" alt="A GAR survey run: idea memo upload → concept review → source selection → final cited report" width="600">
</p>

> **Status (v2.1.0): deployed to AWS and verified live** — end-to-end runs
> against the live arXiv and Anthropic APIs produce complete, cited reports;
> 453 unit / integration tests passing.
>
> - **v1** — the complete governed system, local: agent loop + four
>   governance mechanisms, three clients (Web UI · CLI · MCP server),
>   swappable reranking (BM25 default, opt-in embeddings), directions
>   clustering, per-phase model tiers.
> - **v2.0** — the same backend on AWS: Lambda + DynamoDB + S3 +
>   Secrets Manager, async self-invoke worker.
> - **v2.1** — unified Cognito JWT auth (one path: M2M for MCP/CLI,
>   sign-in for the browser) and public browser hosting (S3 + CloudFront
>   behind a custom domain).

**Just want to run it?** → [Running locally](#running-locally) · [MCP
setup](docs/mcp.md) · [AWS deploy](docs/deploy.md)

**Contents:**
[Why this exists](#why-this-exists-the-design-judgements) ·
[Governance mechanisms](#the-four-governance-mechanisms) ·
[Architecture (AWS)](#architecture) ·
[Local development](#local-development-mode) ·
[Retrieval](#retrieval-treated-as-a-design-judgement-not-a-hardcoded-choice) ·
[Directions clustering](#from-a-list-to-a-map-clustering-candidates-into-directions) ·
[Model tiers](#cost-per-phase-model-tiers) ·
[Three clients](#three-clients-one-governed-loop) ·
[Scope](#scope-v21) ·
[Scale seams](#seven-scale-seams-baked-into-v1) ·
[Running locally](#running-locally) ·
[Repository tour](#repository-tour)

---

## Why this exists (the design judgements)

This is a personal project, intentionally narrow. Each non-trivial choice
has a reason:

### Why an agent loop, not a fixed retrieve→generate pipeline

A literature survey isn't a single keyword search. A useful query depends
on what the previous query returned; a useful adjustment depends on what
the LLM made of the result; sometimes the right move is to re-read the
user's notes, sometimes it's to broaden the search. A fixed pipeline
encodes the shape of "what to do next" up front; an agent loop lets the
LLM decide step by step. The same code path can survey one note or a
200-note vault.

The loop lives in `backend/src/gar_backend/agent/loop.py`. It's three pure
phase functions plus an orchestrator that drives them through HITL gates.

### Why the agent prepares material, not a judgement

Deciding whether an idea is genuinely new — and whether its contribution
matters — is exactly the kind of question the human writing the paper or
proposal needs to own. The judgement depends on how the user frames their
contribution, what slice of the literature they consider authoritative,
and what position they intend to state publicly. An LLM that asserts
"this is novel" is at best confidently wrong and at worst dangerous to
the user — they might quote it in their paper or grant proposal and find
themselves defending an assertion the model invented.

So the system is shaped to **not** say that. The compose-report prompt
explicitly requires hedged language ("the most similar candidate is X;
the main differentiator appears to be Y") and forbids final judgement
statements. The HITL gates force the human into the loop at exactly the
moments where a judgement would otherwise emerge: after the candidates
are gathered, and before the report is saved.

This isn't safety theatre — it changes what the system is for.

### Why grounding is required, not optional

If the agent can quietly cite a paper it didn't actually retrieve, the
report is worse than useless: it leads the user toward an interpretation
they can't verify. So grounding is enforced as a code-level invariant, not
a prompt nicety:

- Every statement about a paper must carry an `[source_name:external_id]`
  citation that exists in the retrieved evidence set (see
  `governance/grounding.py`).
- After the LLM composes the final report, a validator parses it and
  cross-checks each citation against the adopted candidates. If anything
  doesn't match, the LLM is re-prompted with the specific deviation and
  the valid citation list.
- This loop is bounded (configurable, default 2 attempts). If the LLM
  still emits unknown citations, the latest report is accepted **with a
  warning recorded in the audit log** — the user can read both the report
  and the warning and decide.

#### What the audit log actually looks like

The audit log is JSONL — every LLM call, tool dispatch, and validator
pass becomes one structured record carrying a `schema_version` field
(so schema evolution doesn't strand old logs). A representative slice
from a real run, formatted for readability:

```jsonl
{"timestamp":"2026-05-26T06:31:47Z","tool_name":"llm.complete",
 "input":{"model":"claude-sonnet-4-6","message_count":3,"tool_count":2},
 "output":{"text_blocks":1,"tool_uses":4,"stop_reason":"tool_use"},
 "duration_ms":4520,"status":"ok","schema_version":"1.0"}
{"timestamp":"2026-05-26T06:31:48Z","tool_name":"search_arxiv",
 "input":{"query":"multi-agent user interest matching conversational"},
 "output":{"result_count":10},
 "duration_ms":1230,"status":"ok","schema_version":"1.0"}
{"timestamp":"2026-05-26T06:38:32Z","tool_name":"grounding.validate",
 "input":{"attempt":1,"evidence_count":12},
 "output":{"is_valid":true,"citation_count":18,"unknown_count":0,
           "unused_evidence_count":1},
 "duration_ms":3,"status":"ok","schema_version":"1.0"}
```

A run of about 20 LLM messages + 30 tool dispatches lands in roughly
80–100 KB of JSONL. Replay, retrieval-technique comparison, and the
evaluation work in spec §future-work all start from this log.

During development the re-prompt path fired and recovered on a real
smoke run — the validator caught two unknown citations on the first
compose attempt and the second attempt produced a fully-valid report.
Logs from that specific run have since rotated; the path stays
unit-tested in `backend/tests/agent/test_loop.py`.

### Why public and private sources are physically separated

A literature survey is meaningful only against the public record. The
user's unpublished notes are not public. If the agent ever quoted them
outside the local process — e.g., to a web-search API — the user would
leak the very ideas they were trying to refine in private. So the
codebase keeps the two sources in separate packages (`sources/` for
public; `ideas/` for private), routes them through separate tool
registries (see `governance/rbac.py`), and the search prompt contains
an explicit rule against passing private content to web search.

The same RBAC machinery means **the private tool is structurally absent**
from the LLM's tool list when the caller's role doesn't have private
access — not refused at call time, but unmentioned in the schema. Since
v2.1 every caller is a real identity (the verified Cognito token's `sub`
becomes the run's owner); roles are still owner-only today, and the
multi-role seam stays built in.

---

## The four governance mechanisms

One file per concern, under `backend/src/gar_backend/governance/`:

| File | What it does | Visible artifact |
|---|---|---|
| `audit.py` | Structured JSONL log of every LLM call, tool dispatch, and grounding check. Schema-versioned. | `audit.jsonl` locally; one S3 object per record on AWS |
| `hitl.py` | State machine for the three approval gates (concept review → source selection → report approval), plus one-step **back** transitions (sources → concept, report → sources; the retained candidate pool is re-presented, no re-search). Pure functions over a frozen `RunState`; durable for free. | `RunState.status` |
| `grounding.py` | Citation parser + validator. Catches fabricated and malformed citations. | `GroundingReport` audit entries |
| `rbac.py` | Public/private tool registries. Tools are placed in buckets by role; non-owner roles never see private tools in the schema. | `ToolRegistry.tools_for(ctx)` |

The agent loop calls into each of these in a way the audit log makes
externally observable: every step produces a record. A reader who wants
to understand what the agent actually did on a given run reads
`audit.jsonl` — there is no shadow path.

---

## Architecture

What is deployed today (v2.1): the browser loads a React SPA from S3 +
CloudFront, signs in through the Cognito Hosted UI, and calls the same
FastAPI app that runs locally — packaged with Docker (arm64/Graviton),
served on Lambda via **Mangum** behind a Function URL. Machine clients
(MCP / CLI) skip the browser and authenticate with a Cognito M2M token.

```
 Browser ──► CloudFront ──► S3 (React SPA + runtime config.json)
    │          sign-in: Cognito Hosted UI (auth-code + PKCE)
    │
    │ Bearer JWT            ┌───── AWS · ap-northeast-1 (backend) ─────┐
    ├──────────────────────►│ Lambda Function URL (auth NONE + CORS)   │
    │                       │   │  Cognito JWT gate (api/auth.py)      │
 MCP / CLI                  │   ▼                                      │
 (Cognito M2M token)        │ Lambda ── Mangum ──► FastAPI             │
                            │   │       (the same app as local dev)    │
                            │   │  async self-invoke: one segment per  │
                            │   │  invocation, to the next HITL gate   │
                            │   ▼                                      │
                            │ DynamoDB (RunStore, durable gates)       │
                            │ S3 (candidate pool + audit records)      │
                            │ Secrets Manager (Anthropic + Voyage)     │
                            └──────────────────┬───────────────────────┘
                                               ▼
                    arXiv API · Anthropic API (Haiku + Sonnet) · Voyage API
```

- **Auth** — the Function URL is `NONE` (no SigV4); every run/gate route is
  gated in-app by **Cognito JWT verification** (`api/auth.py`). One path for
  everyone: machine clients use the OAuth2 client-credentials (M2M) grant,
  the browser signs in with auth-code + PKCE; both send
  `Authorization: Bearer <jwt>`.
- **State** — `RunState` lives in **DynamoDB** (one item per run, a
  `tenant-index` GSI for listing). The sources gate's large candidate pool
  would blow DynamoDB's 400 KB item limit, so it is offloaded to **S3** and
  rehydrated on read. The **audit log** is a durable S3 sink — one immutable
  object per record, because a run is split across multiple Lambda
  invocations and a single per-run object would be overwritten.
- **Async execution** — a survey segment (derive / search / compose) runs for
  minutes, far past the 30 s Function URL cap. So a request **schedules** the
  segment and returns immediately; the Lambda **self-invokes asynchronously**
  to run it under the full 15-minute budget, and the client polls
  `GET /runs/{id}`. Each HITL gate ends one invocation; approval starts the
  next. Step Functions orchestration is the planned evolution of this seam.
- **Secrets** — the Anthropic key (and the optional Voyage key) lives in
  **Secrets Manager**, fetched once per cold start; never in the image, an
  env var, or git.
- **Frontend hosting** — a private S3 bucket behind CloudFront (OAC) on a
  custom domain. Auth settings and the API base URL arrive via a runtime
  `config.json`, so one build serves any environment.

The governance pillars run unchanged in the cloud: **grounding** is the same
compose-time check; **HITL** gates are durable across invocations in
DynamoDB; the **audit log** keeps its schema (`schema_version`) on S3;
**role-based access** still hides private-idea tools; and the boundary
**auth check** (seam #7) is real Cognito JWT verification.

### How it got here (v1 → v2.0 → v2.1)

v1 built the complete governed system running locally — same loop, gates,
governance, and clients. v2.0 lifted the **identical** `gar_backend.main:app`
to AWS in small, independently deployable slices (`docs/plan.md` §3): nothing
about the agent changed, only where state lives and how the process is
invoked. v2.1 replaced the interim shared-key gate with unified Cognito JWT
auth (D-206), added owner-scoped data and sessions (D-202 / D-204), and made
the browser public — it had deliberately waited for real per-user auth
rather than ship a weak shared-key-in-JS (the Option-C call; `docs/plan.md`
§10). Each step was verified live end-to-end before the next. The seven
scale seams listed further below are what made the lift localized rather
than a rewrite.

## Local development mode

The same codebase runs with no AWS at all — this is how the tests run and
how you develop. With no Cognito pool configured, auth is disabled; the
`RunStore` is an in-process map; the audit sink is a local `audit.jsonl`;
the async worker is a fire-and-forget task on the serving event loop.

```
┌─────────────────────┐         ┌──────────────────────────────────────┐
│ Vite + React + TS   │  HTTP   │ FastAPI                              │
│ (7 views, polling)  │ ◄────►  │  ├─ api/        REST · auth · worker │
└─────────────────────┘         │  ├─ agent/      LLM client + loop    │
                                │  ├─ governance/ audit/hitl/grounding │
                                │  │                /rbac              │
                                │  ├─ sources/    public retrieval     │
                                │  ├─ ideas/      private (Markdown)   │
                                │  ├─ reports/    save to vault        │
                                │  ├─ retrieval/  rerank + directions  │
                                │  └─ state/      RunStore             │
                                └────┬──────────────┬───────────┬──────┘
                                     │              │           │
                                     ▼              ▼           ▼
                                  arXiv API   Anthropic API   Local vault
                                  (rate-      (Claude Haiku   (Markdown
                                  limited,    + Sonnet,       files + .ignore)
                                  back-off)   per phase)
```

- **Frontend**: 7 views routed by `RunState.status`; the final report renders
  as Markdown; while a segment runs, the browser polls run state plus an
  activity feed read back from the audit log.
- **Public source**: arXiv via its public API. The implementation is
  generic (`PublicSource` Protocol) so adding PubMed / Semantic Scholar /
  Crossref later is a localized change.
- **Private source**: the user's Markdown idea notes (an Obsidian vault
  or any folder). Markdown only; `.gitignore` and `.ignore` are honored.
- **Reranker**: candidates are ordered by concept-relevance before the
  sources gate. Default is dependency-free BM25; an opt-in semantic
  reranker calls an external embeddings API (Voyage) and additionally
  clusters the pool into topic *directions* (see the two sections below).
  Voyage is therefore an optional fourth external dependency, used only
  when semantic reranking is enabled.

---

## Retrieval treated as a design judgement, not a hardcoded choice

Different retrieval methods (keyword, semantic search, rerank, ...) have
different failure modes, so the codebase treats retrieval as an
**interchangeable technique inside the agent loop**, not a fixed step
before generation. What began as a seam is now a working stack:

- **Recall-first search.** The search phase is prompted for breadth —
  decompose the concept into facets, query each with varied wording — and
  the user's original note phrases are injected alongside the summarized
  concept so distinctive terms aren't lost. A `recall@K` instrument
  (`retrieval/recall.py`) measures how much of a known relevant set the
  search recovers.
- **A swappable reranker.** Candidates are ordered by concept-relevance
  before the sources gate, behind a `Reranker` Protocol
  (`retrieval/rerank.py`). The default is **BM25** — dependency-free,
  deterministic, always available. `GAR_RERANKER=embedding` swaps in a
  **semantic reranker** (`retrieval/embedding.py`) that scores by cosine
  similarity over an external embeddings API (Voyage by default; any
  OpenAI-style endpoint). Why bother: lexical signals reward vocabulary
  *overlap*, so they surface generic high-frequency-term papers and bury
  relevant work phrased differently — a bias measured on live runs (see
  `docs/plan.md` §5–§6). Embeddings score by *meaning* and correct it. If the
  embeddings API errors, the reranker logs a warning and falls back to
  BM25 — a rerank failure never fails a run.
- **Cross-query provenance.** Each candidate records which query angles
  surfaced it (`support` / `matched_queries`), carried to the sources gate
  as metadata.
- **One shape, uniform downstream.** `PublicSource` is a Protocol (arXiv
  is the implementation today; PubMed / Semantic Scholar / vector indexes
  plug in behind the same shape), and every retrieval call produces a
  `SearchResult` with a stable `(source_name, external_id)` pair, so the
  grounding validator and the reranker work identically across sources.

Every retrieval and rerank call is audited with input, output count, and
duration — so comparing techniques head-to-head, or replaying a saved
query set against a different implementation, is something the data
already supports.

---

## From a list to a map: clustering candidates into directions

A survey that hands back 300 candidates as one flat list pushes all the
sense-making onto the human. When the semantic reranker is enabled, GAR
goes further and **clusters the candidate pool into topic "directions"** —
reusing the embeddings it already computed for reranking (memoized, so no
extra API cost).

- **How.** A small, dependency-free k-means (`retrieval/directions.py`)
  over the unit-normalized embeddings, with deterministic seeding so a run
  is reproducible. Each cluster gets representative titles (its
  centroid-nearest members); the cluster the *concept* embedding falls in
  is flagged "nearest your idea."
- **In the report.** The compose phase names each direction and writes a
  **positioning map** in §4 — where the idea sits among the directions,
  which are core vs. adjacent vs. out of scope — still hedged, still
  leaving the novelty judgement to the human.
- **At the sources gate (Web UI).** Candidates are presented **grouped by
  direction**, concept-nearest first, off-topic groups collapsed, with an
  "adopt the top N of this group" shortcut. The grouping is server-side
  structure available to any client, so it stays consistent rather than
  improvised per client.
- **Robustness.** Only the top-N most relevant candidates are clustered
  (`GAR_DIRECTIONS_POOL`, default 200). Because the list is rerank-ordered,
  this drops the off-topic tail — which, left in, lets the far-apart
  seeding pick outliers as cluster centers and collapse everything
  on-topic into one mega-cluster (a degeneration observed live; see
  `docs/plan.md` §6).
- **Graceful absence.** In BM25 mode there are no embeddings and therefore
  no directions: the report omits the map and the gate shows a single
  relevance-ordered list. Nothing breaks.

---

## Cost: per-phase model tiers

The agent doesn't use one model for everything. A `ModelPolicy` assigns a
model per phase: **Haiku** for concept derivation and the search loop (the
token-heaviest phase, where abstracts accumulate in context), and
**Sonnet** for composing the report (the human-facing deliverable, where
citation discipline and hedged synthesis matter most). Each call records
its model in the audit log, so a run's trace shows which tier ran where.
Any phase can be overridden (`GAR_MODEL_DERIVE` / `GAR_MODEL_SEARCH` /
`GAR_MODEL_COMPOSE`), and `GAR_THOROUGH=1` escalates the search phase to
the compose-tier model for a high-stakes run. The LLM client stays a
Protocol, so the Anthropic↔Bedrock swap is unaffected.

---

## Three clients, one governed loop

The same agent loop is reachable three ways. The *ideas* (private notes)
source has two interchangeable implementations behind one shape; the
client picks which by what it sends:

| Client | Ideas source impl | What the backend sees | Where the report goes |
|---|---|---|---|
| **CLI** (`gar /path/to/vault`) | `IdeasSource` — walks the filesystem, honors `.gitignore` + `.ignore`, returns `file://` URLs | A vault path it can read | Saved to the vault folder; filename appended to `.ignore` |
| **Web UI** (Vite + React picker) | `InMemoryIdeasSource` — operates on note contents POSTed from the browser | An array of `(path, content)` pairs | The user downloads / copies from the UI; no backend filesystem access |
| **MCP server** (`gar-mcp`, stdio) | `InMemoryIdeasSource` — note contents passed by the MCP client | An array of `(path, content)` pairs | `get_report` returns the Markdown; the MCP client saves it |

Both ideas-source implementations satisfy the same duck-typed surface
(`.name`, `.list_all()`, `.search()`). The agent loop, audit log, HITL
gates, grounding validator, and RBAC layer don't know or care which one
is mounted. The choice is made at the API boundary based on which field
the `POST /runs` request carries (`vault_path` vs `notes_content`).
Against the cloud backend, all three authenticate the same way: a Cognito
JWT — M2M client-credentials for the CLI / MCP server, Hosted-UI sign-in
for the browser.

This is *why* these code paths exist side by side: the CLI gives a
filesystem-rooted local workflow (with vault write-back and ignore
accounting); the Web UI and the MCP server give backend-agnostic
workflows that work identically against a future AWS-deployed backend.
The shared agent loop and governance layer keep the surfaces
behavior-equivalent without parallel maintenance.

### The MCP server exposes the gates, not the tools

`gar-mcp` lets an MCP client (Claude Code, Claude Desktop) drive a survey.
The deliberate design choice: it exposes **run management and the three
HITL gates** — `start_survey`, `get_run_status`, `review_concept`,
`select_sources`, `approve_report`, `go_back`, `get_report`, `list_runs`
— and **not** GAR's low-level retrieval tools.

That matters because the whole point of GAR is that every step is
grounded, gated, and audited. If the MCP surface offered a raw
`search_arxiv`, the *client's* LLM could run the retrieval-and-compose
loop itself and hand back a "survey" that never passed grounding
validation, never stopped at a human gate, and left no audit trail — the
central claim would break exactly at the protocol boundary. Exposing the
gates instead makes GAR a **governed sub-agent**: the MCP client gets to
orchestrate *when* to advance, but the governance layer still owns *how*
each step runs. The gate tools' descriptions carry the last-mile rule —
get a human decision before calling them — because that mile lives in the
client's behavior.

Two design seams make this cheap and forward-compatible:

- **Thin client over the REST API.** The server doesn't import the
  backend; it calls the same HTTP API the Web UI uses (`GAR_API_URL`,
  default `http://localhost:8000`). Pointing it at the cloud backend
  changes only that URL and the auth header — the same `gar-mcp` drives
  the deployed Function URL. This extends scale seam #2 (UI never calls
  AWS directly) to a third surface.
- **Role-gated tools.** A `GAR_MCP_ROLE` (`public` by default) selects
  which tools appear. Tools above the role are *absent from the schema*,
  not refused at call time — the same structural-absence principle as the
  RBAC layer. Only public tools ship today; the seam is ready for an
  owner-only ideas search later.

MCP-driven runs are audited like any other: every request carries
`X-GAR-Client: mcp`, recorded on each audit record (`schema_version`
1.1), so the log attributes every run to the surface that drove it.

Configure it for Claude Code with a repo-root `.mcp.json`; see
[`docs/mcp.md`](docs/mcp.md) for that and the Claude Desktop equivalent.

---

## Scope (v2.1)

### Does

- Read a single Markdown file or a folder of them; honor `.gitignore` and
  a sibling `.ignore` (used by the tool itself to skip its own reports).
- Derive a concise concept (a lead sentence + facet bullets) from the
  user's notes via Claude.
- Search arXiv iteratively with the agent loop deciding queries,
  prioritizing recall (facet / synonym breadth + original-note phrases).
- Rerank candidates by concept-relevance — BM25 by default, opt-in
  semantic embeddings — and cluster them into topic *directions*, surfaced
  as a positioning map in the report and a grouped sources gate in the UI.
- Run each phase on a cost-appropriate model tier (Haiku for
  derive / search, Sonnet for the report).
- Let the user edit the concept, select adopted candidates, and approve
  the final report — or step **back** one gate (sources → concept,
  report → sources) to revise a decision (Web UI buttons and MCP
  `go_back`; the CLI's gates are forward-only).
- Compose a structured Markdown report with required sections (concept,
  referenced notes, similar related work, hedged assessment, development
  suggestions, references split into adopted vs not).
- Save the report with a date-based filename (suffix on same-day reruns),
  never overwriting, and append the filename to `.ignore`.
- Show progress while a segment runs: the browser polls run state and an
  activity feed derived from the audit log.
- Authenticate every client through one Cognito path — M2M
  client-credentials for the MCP/CLI, Hosted-UI sign-in for the browser —
  with each run owner-scoped to the verified identity.
- Run each survey segment asynchronously on AWS with run state durable in
  DynamoDB and the audit trail in S3; list, download, and delete past
  sessions.

### Doesn't (Future Work, with explicit seams left)

Each "doesn't" below has a matching convention in the codebase that keeps
it cheap to add later — see [Seven scale seams](#seven-scale-seams-baked-into-v1).

- **PDF / image ingestion** on the private side. The reader interface is
  ready to accept new file types; only Markdown is wired.
- **Public-source PDF body extraction**. arXiv returns title + abstract +
  metadata only. The seam to add full-text retrieval is in the
  source interface.
- **Additional public sources**. PubMed, Semantic Scholar, Crossref,
  IEEE Xplore — each one is a new `PublicSource` implementation.
- **Web search**. The grounding side is designed to accept Text Fragments
  URLs as citations, but no web-search adapter is wired.
- **Structure-aware candidate selection & count-sizing.** Directions
  cluster the pool, but selecting a diverse top-set (MMR-style) and
  probing result counts to size the search up front are future work
  (see `docs/plan.md` §6).
- **Multi-tenant operation**. Per-user identity landed in v2.1 and every
  record carries `tenant_id`, but there is one tenant today — no tenant
  onboarding, quotas, or isolation policies.
- **Step Functions orchestration & per-tenant CMK**. The async self-invoke
  worker realizes the durable-HITL seam; Step Functions wait-for-callback
  is its planned evolution.
- **Bedrock-backed LLM**. The `LLMClient` Protocol is the swap point and the
  config slot is wired (`GAR_LLM_PROVIDER`, `BedrockLLM` stub); the Bedrock
  call itself is unimplemented.
- **Streaming token output**. The SSE endpoint streams audit events, not LLM
  tokens; the browser no longer consumes it (it polls).

---

## Seven scale seams baked into v1

These are conventions the v1 codebase followed so that adding the missing
pieces in [Doesn't](#doesnt-future-work-with-explicit-seams-left) above
wouldn't require a rewrite. None of them add meaningful code volume.
v2.x was the test of that bet — each item below records whether the seam
has been cashed in.

1. **`tenant_id` everywhere.** Every audit record, `RunState`, and
   adopted source carries one. Still a single `"default"` tenant — not
   yet cashed in.
2. **The UI never calls AWS directly.** Even in dev, the frontend talks
   only to the FastAPI backend. **Cashed in:** the hosted SPA (and the
   MCP server) still talk only to the Function URL — one hop.
3. **Agent state is externalised.** `RunState` is a frozen dataclass
   saved to a `RunStore`. **Cashed in:** v2.0 dropped `DynamoDbRunStore`
   in as the predicted 1-class swap (plus an S3 pool offload).
4. **HITL gates are durable state, not in-flight awaits.** When the
   agent reaches a gate, its state on disk is enough to resume from a
   different process — the Step-Functions-`wait-for-callback` pattern,
   written for in-process v1. **Cashed in:** on AWS each gate really does
   end one Lambda invocation, and approval starts the next.
5. **The LLM client is a Protocol.** Anthropic ↔ Bedrock is a one-line
   constructor swap. Not yet cashed in — `BedrockLLM` is a wired stub
   (`GAR_LLM_PROVIDER`).
6. **Audit log carries `schema_version`.** Schema evolution doesn't
   strand old logs. **Cashed in** at 1.1, when client attribution
   (`X-GAR-Client`) was added without stranding 1.0 records.
7. **Authorization is a function at the API boundary.** v1 stubbed it
   always-True at the exact call sites where a real check belonged.
   **Cashed in:** v2.1 replaced the stub with Cognito JWT verification.

---

## Running locally

Python 3.13 is pinned. The repo is a uv workspace (`backend/` and
`infra/` are members); the frontend is a separate npm project.

```bash
# Install
uv sync --all-packages
(cd frontend && npm install)

# Configure
cp .env.example .env
# Edit .env to add your ANTHROPIC_API_KEY

# Run (two terminals)
uv run --package gar-backend uvicorn gar_backend.main:app --reload --port 8000
(cd frontend && npm run dev)
# Open http://localhost:5173
```

The backend writes its audit log to `./audit.jsonl` (gitignored). The
frontend's Vite dev server proxies `/runs` and `/healthz` to the backend
so the page can use relative URLs.

### Deploying to AWS

The same backend runs on AWS — see **`docs/deploy.md`** for the full
deploy / re-deploy / destroy runbook. In short, from `infra/` with `deploy`
credentials exported and Docker running:

```bash
cdk deploy GarDataStack GarAuthStack GarBackendStack GarFrontendStack \
  --require-approval never
```

then set the Anthropic key into its Secrets Manager secret and point the MCP
server at the Function URL with its Cognito M2M credentials
(`GAR_API_URL` + `GAR_COGNITO_*`). DynamoDB, S3 (state pool + audit log), the
Cognito pool, Lambda + the JWT gate, and the CloudFront-hosted SPA come up
across the four stacks.

### CLI — local-mode shortcut

For terminal users who don't want a browser in the loop:

```bash
uv run --package gar-backend gar /path/to/vault
```

`gar` walks the vault on the local filesystem, drives the same agent
loop, and prompts at each HITL gate (concept review / source selection
/ report approval) as terminal interactions. Concept editing opens
`$EDITOR`; the final approved report is written into the vault folder
with the filename appended to `.ignore` (same behavior as the original
local-mode HTTP flow).

The browser UI uses the *content-upload* path instead (no filesystem
access on the backend side) and exists alongside the CLI; the agent
loop and governance layer are shared. See
[Three clients, one governed loop](#three-clients-one-governed-loop)
above.

### MCP server — drive GAR from an MCP client

`gar-mcp` speaks the Model Context Protocol over stdio, so Claude Code or
Claude Desktop can run a survey through the governed gates. It is a thin
client of the backend's REST API, so the backend must be running:

```bash
# Terminal 1: the backend
uv run --package gar-backend uvicorn gar_backend.main:app --port 8000

# Terminal 2: the MCP server (usually launched by the MCP client, not by hand)
GAR_API_URL=http://localhost:8000 uv run --package gar-backend gar-mcp
```

Configuration is by environment: `GAR_API_URL` (default
`http://localhost:8000`), `GAR_MCP_ROLE` (`public` by default), and — for the
cloud backend — the Cognito M2M variables (`GAR_COGNITO_TOKEN_ENDPOINT` /
`_CLIENT_ID` / `_CLIENT_SECRET` / `_SCOPE`), unneeded locally. For the client
config, copy
`.mcp.json.example` (Claude Code) or run
`./scripts/print-mcp-config.sh claude-desktop` to get a paste-ready block
with the absolute path filled in. See [`docs/mcp.md`](docs/mcp.md) for
both, the tool list, and why the surface is the gates rather than the raw
tools.

### Optional configuration (retrieval & cost)

All optional; sensible defaults shown. Set in `.env` (backend) or in the
MCP / CLI environment. With the defaults the backend needs no extra
service and no embeddings key.

| Variable | Default | Effect |
|---|---|---|
| `GAR_RERANKER` | `bm25` | `embedding` enables semantic rerank + directions clustering |
| `VOYAGE_API_KEY` / `GAR_EMBED_API_KEY` | _(unset)_ | embeddings API key (required for `embedding` mode) |
| `GAR_EMBED_MODEL` / `GAR_EMBED_URL` | `voyage-3.5` / Voyage | override the embeddings model / endpoint |
| `GAR_DIRECTIONS_K` | auto: `clamp(round(n/40),3,7)` | number of clusters |
| `GAR_DIRECTIONS_POOL` | `200` | top-relevance candidates to cluster (drops the off-topic tail) |
| `GAR_MODEL_DERIVE` / `_SEARCH` / `_COMPOSE` | Haiku / Haiku / Sonnet | per-phase model override |
| `GAR_THOROUGH` | _(off)_ | escalate the search phase to the compose-tier model |

### Tests

```bash
uv run --package gar-backend pytest backend/tests/   # 453 tests
(cd frontend && npm run build)                       # type-check + bundle
```

Tests are offline: the arXiv source is exercised via `httpx.MockTransport`;
the LLM client is mocked via a stub that returns pre-baked `LLMResponse`s;
AWS is mocked with `moto` (DynamoDB / S3 / Secrets Manager). No tests require
a real API key or live AWS.

---

## Repository tour

```
backend/src/gar_backend/
├── main.py             FastAPI app + Mangum handler (HTTP + async worker event)
├── secrets.py          resolve the Anthropic key (env or Secrets Manager)
├── api/                HTTP layer
│   ├── runs.py         POST /runs · GET /runs · GET/DELETE /runs/{id} · /report
│   ├── gates.py        POST /runs/{id}/gates/{concept,sources,report}
│   ├── stream.py       GET /runs/{id}/events  (SSE; the browser polls instead)
│   ├── segments.py     run a segment off the request (in-process / Lambda self-invoke)
│   ├── agent_wiring.py build AgentContext from a request or a stored run
│   ├── deps.py         DI providers (singletons; overridden in tests)
│   └── auth.py         Cognito JWT gate (disabled when no pool configured)
├── agent/
│   ├── loop.py         orchestrator + 3 phase functions
│   ├── prompts.py      system prompts per phase
│   ├── tools.py        AgentTool wrappers + dispatch w/ audit
│   └── llm.py          LLMClient Protocol + AnthropicLLM + BedrockLLM (seam)
├── governance/         audit (file + S3 sinks) / hitl / grounding / rbac
├── sources/
│   ├── base.py         PublicSource Protocol + SearchResult
│   └── arxiv.py        arXiv source w/ ToU-compliant rate limit + 429 retry
├── ideas/
│   ├── walker.py       .gitignore- and .ignore-aware folder walker
│   ├── reader.py       Markdown loader (PDF interface stubbed for future)
│   └── search.py       keyword search returning SearchResult
├── reports/
│   ├── naming.py       date-based filenames + .ignore accounting
│   ├── builder.py      save composed report to vault
│   └── linkify.py      turn citations into Markdown links
├── retrieval/
│   ├── rerank.py       Reranker Protocol + BM25 (default)
│   ├── embedding.py    opt-in semantic reranker + directions clustering
│   ├── directions.py   k-means over embeddings → topic directions
│   └── recall.py       recall@K instrument
├── state/
│   └── runs.py         RunStore Protocol + InMemory + DynamoDb (S3 pool offload)
└── mcp_server/         FastMCP gates over stdio — thin REST client
    ├── server.py       entry point (gar-mcp)
    ├── tools.py        gate tools + dispatch
    ├── client.py       httpx wrapper (X-GAR-Client + Cognito M2M bearer)
    └── models.py       Pydantic I/O shared with the API

frontend/src/
├── App.tsx             auth gate + status-driven view router
├── lib/
│   ├── api.ts          typed fetch wrappers
│   ├── config.ts       base URL (runtime config) + Cognito bearer header
│   ├── runtimeConfig.ts fetch /config.json (local → no-auth fallback)
│   ├── auth.ts         Cognito login (oidc-client-ts, auth-code + PKCE)
│   └── poll.ts         useRunProgress hook (polls until the next gate)
└── views/              Login / Start / ConceptReview / SourceSelection /
                        FinalReport / Completed / Processing (polling)

infra/                  AWS CDK (Python) — Data + Auth + Backend + Frontend deployed;
                        Workflow scaffold (see docs/deploy.md)
backend/tests/          453 tests, mirrors src/ layout
docs/                   spec.md (working spec, Japanese) · plan.md (decision log) ·
                        deploy runbook · architecture diagrams · MCP guide
CLAUDE.md               Notes for Claude Code working in this repo
```

---

## Provenance and credits

- Public-source data in any report is retrieved via the arXiv API under
  its [Terms of Use](https://info.arxiv.org/help/api/tou.html). The
  retrieval client respects the documented "no more than one request
  every three seconds, and a single connection at a time" limit and
  applies a 3 → 6 → 12-second exponential back-off on HTTP 429 and on
  read timeouts.
- LLM inference is via the Anthropic Claude API.
- When semantic reranking is enabled (`GAR_RERANKER=embedding`), candidate
  title+abstract text and the derived concept are embedded via the Voyage
  AI API. This is **opt-in**; the default BM25 path uses no external
  embeddings service. (The concept already goes to the LLM provider, so
  the marginal exposure is small — and it stays local under the default
  reranker.)
- This is a personal project. No employer code, customer data, or
  internal know-how is in this repository.

---

## License

MIT — see [LICENSE](LICENSE).
