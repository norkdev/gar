# GAR — Architecture Diagrams

Visual companion to `README.md` (narrative) and `spec.md` (contract). Diagrams
are [Mermaid](https://mermaid.js.org/) — they render natively on GitHub and in
VS Code's Markdown preview. Start with the **overview**, then dive into any
component.

The system decomposes into six components:

| # | Component | Backend package(s) | What it owns |
|---|-----------|--------------------|--------------|
| A | [Clients & API boundary](#a-clients--api-boundary) | `api/`, `main.py`, `mcp_server/`, `cli.py` | three clients, Cognito auth, routing, the async worker |
| B | [Agent loop](#b-agent-loop) | `agent/` | plan → act → judge → repeat, between the gates |
| C | [Governance layer](#c-governance-layer) | `governance/` | the four pillars: grounding, HITL, audit, RBAC |
| D | [Retrieval & knowledge sources](#d-retrieval--knowledge-sources) | `retrieval/`, `sources/`, `ideas/`, `reports/` | public vs private retrieval, rerank, clustering, compose |
| E | [State & persistence](#e-state--persistence) | `state/`, `governance/audit.py` | durable run state, candidate pool, audit trail |
| F | [AWS infrastructure](#f-aws-infrastructure) | `infra/` | the CDK stacks and deployed cloud resources |
| G | [Authentication & authorization](#g-authentication--authorization) | `api/auth.py`, `api/deps.py`, `governance/rbac.py`, Cognito | one auth path: token issuance → JWT verify → `AccessContext` → RBAC |

---

## Overview

The hard line down the middle is the spec's non-negotiable: **public sources
and private ideas never mix**. Three clients drive one governed agent loop
through three human-in-the-loop gates; every action is grounded and audited.

```mermaid
flowchart TB
  subgraph Clients
    WEB["Web UI · React SPA"]
    MCPC["MCP server · gar-mcp<br/>(stdio)"]
    CLI["CLI · gar"]
  end

  subgraph Boundary["API boundary — FastAPI on Lambda (Mangum)"]
    AUTH["Cognito JWT gate<br/>auth.py → AccessContext"]
    ROUTES["Routes<br/>/runs · /gates · /activity"]
    WORKER["Async self-invoke worker<br/>segments.py"]
  end

  subgraph Core["Agent core (agent/)"]
    LOOP["Agent loop<br/>run_until_gate · 3 phases"]
    GOV["Governance<br/>grounding · HITL · audit · RBAC"]
    RET["Retrieval<br/>rerank · directions · recall"]
  end

  subgraph Knowledge["Knowledge (segregated)"]
    SRC["Public sources<br/>PublicSource → arXiv"]
    IDEAS["Private ideas<br/>Markdown vault"]
    REP["Reports<br/>builder · linkify"]
  end

  subgraph Persistence
    RUNS["RunStore<br/>InMemory / DynamoDB + S3"]
    AUD["Audit sink<br/>File / S3 (JSONL)"]
  end

  subgraph Ext["External APIs"]
    ARXIV["arXiv API"]
    ANTH["Anthropic API<br/>Haiku + Sonnet"]
    VOY["Voyage API<br/>(opt-in embeddings)"]
  end

  WEB --> AUTH
  MCPC --> AUTH
  CLI --> AUTH
  AUTH --> ROUTES
  ROUTES --> LOOP
  ROUTES --> WORKER
  WORKER --> LOOP
  LOOP --> GOV
  LOOP --> RET
  LOOP --> SRC
  LOOP --> IDEAS
  LOOP --> REP
  SRC --> ARXIV
  RET --> VOY
  LOOP --> ANTH
  LOOP --> RUNS
  GOV --> AUD

  classDef pub fill:#bbdefb,stroke:#0d47a1,color:#0d2c5e;
  classDef priv fill:#ffe0b2,stroke:#e65100,color:#7a2e00;
  class SRC,ARXIV pub;
  class IDEAS priv;
```

> 🔵 public-knowledge path · 🟠 private-idea path. The agent **prepares grounded
> material; the human judges novelty** — never the agent.

---

## A. Clients & API boundary

Three clients, **one auth path**: the backend verifies a Cognito JWT and builds
an `AccessContext(tenant_id, user_id, role)`. The browser signs in via
authorization-code + PKCE through the Hosted UI; machine clients (MCP, CLI) use
the OAuth2 client-credentials (M2M) grant. The Function URL itself is auth
`NONE` — the gate is **in-app** (`api/auth.py`). Long work runs off-request: a
segment is scheduled, the Lambda **self-invokes asynchronously**, and the client
polls.

```mermaid
flowchart TB
  subgraph clients["Clients"]
    WEB["Web UI (React)<br/>oidc-client-ts · PKCE"]
    MCPC["gar-mcp (stdio)<br/>M2M bearer"]
    CLI["gar CLI<br/>M2M bearer"]
  end

  COG["Cognito User Pool<br/>browser client + M2M client"]
  WEB -. "Hosted UI sign-in" .-> COG
  MCPC -. "client_credentials" .-> COG
  CLI -. "client_credentials" .-> COG

  FURL["Lambda Function URL<br/>auth NONE + CORS"]
  WEB -- "Bearer JWT" --> FURL
  MCPC -- "Bearer JWT" --> FURL
  CLI -- "Bearer JWT" --> FURL

  subgraph lambda["FastAPI on Lambda (main.handler + Mangum)"]
    AUTH["auth.py · CognitoVerifier<br/>issuer / JWKS / sig / exp / scope<br/>→ AccessContext"]
    R1["runs.py<br/>POST/GET/DELETE /runs<br/>/report · /activity · /back"]
    R2["gates.py<br/>/runs/&#123;id&#125;/gates/&#123;concept,sources,report&#125;"]
    R3["stream.py<br/>/runs/&#123;id&#125;/events (SSE; unused by browser)"]
    SEG["segments.py · SegmentRunner"]
  end

  FURL --> AUTH
  AUTH --> R1
  AUTH --> R2
  AUTH --> R3
  R1 --> SEG
  R2 --> SEG

  SELF["Lambda self-invoke<br/>(main.handler worker branch)"]
  SEG -- "InvokeAsync" --> SELF
  SELF --> LOOP["run_until_gate (agent loop)"]
  SEG -- "in-process (local dev)" --> LOOP

  AUTH -. "GAR_COGNITO_ISSUER unset → open<br/>(local dev / tests)" .-> R1
```

---

## B. Agent loop

An **agent loop, not a fixed pipeline** (spec). `run_until_gate` loads state,
runs the phase function for the current status, persists, and returns when it
hits an `AWAITING_*` gate or a terminal state. Three phases sit between the
three gates. The LLM plans tool calls; the registry dispatches them; results
accumulate; the model decides whether to continue. Per-phase **model tiers**
keep cost down (Haiku for the high-volume phases, Sonnet for the report).

```mermaid
flowchart TB
  START(["run_until_gate(run_id)"]) --> LOAD["load RunState from RunStore"]
  LOAD --> DISPATCH{"status?"}

  DISPATCH -- DERIVING_CONCEPT --> P1["phase_derive_concept<br/>read idea notes → concept<br/><i>tier: Haiku</i>"]
  DISPATCH -- SEARCHING --> P2["phase_search<br/>query → rerank → cluster<br/><i>tier: Haiku</i>"]
  DISPATCH -- EVALUATING --> P3["phase_compose_report<br/>compose + ground<br/><i>tier: Sonnet</i>"]

  subgraph inner["Inner reason/act loop (per phase)"]
    THINK["LLMClient.complete()<br/>audit: llm.complete"] --> TC{"tool calls?"}
    TC -- yes --> REG["ToolRegistry.dispatch<br/>search_* · search_ideas"]
    REG --> ACC["accumulate results"] --> THINK
    TC -- no --> DONE["phase result"]
  end

  P1 --> inner
  P2 --> inner
  P3 --> inner

  DONE --> SAVE["persist state → store"]
  SAVE --> GATE{"AWAITING_* or terminal?"}
  GATE -- "yes" --> RET(["return — client polls / human acts"])
  GATE -- "no" --> DISPATCH

  THINK -. "Protocol seam" .-> LLM["LLMClient<br/>AnthropicLLM ⟷ BedrockLLM<br/>(GAR_LLM_PROVIDER)"]
```

> Resume-after-gate is the **durable-state / wait-for-callback** pattern: the
> API transitions state via `hitl.py` on human approval, then calls
> `run_until_gate` again.

---

## C. Governance layer

The four pillars are code, not slogans. They wrap every step of the loop.

```mermaid
flowchart TB
  subgraph P1["① Grounding required — grounding.py"]
    G1["validate_report(report, candidates)"] --> G2{"every claim cites<br/>a retrieved source?"}
    G2 -- no --> G3["grounding-retry<br/>recompose with feedback"]
    G2 -- yes --> G4["pass · audit grounding.validate"]
    G3 --> G1
  end

  subgraph P2["② Human-in-the-loop — hitl.py + gates.py"]
    H1["3 gates: concept · sources · report"]
    H2["agent prepares; human approves<br/>before private access / conclusions"]
    H1 --> H2
  end

  subgraph P3["③ Audit log — audit.py"]
    A1["AuditLogger.log(AuditRecord)"] --> A2["AuditSink<br/>File / S3 (JSONL, one object/record)"]
    A2 --> A3["AuditReader.read_for_run<br/>→ GET /runs/&#123;id&#125;/activity"]
  end

  subgraph P4["④ Role-based access — rbac.py + tools.py"]
    R1["AccessContext(tenant_id, user_id, role)"]
    R2["ToolRegistry: public bucket | private bucket"]
    R3["non-owner → idea tool NOT registered<br/>(uncallable, not just refused)"]
    R1 --> R2 --> R3
  end

  LOOP(["agent loop step"]) --> P1
  LOOP --> P3
  LOOP --> P4
  GATES(["gate POST"]) --> P2
```

### HITL state machine

```mermaid
stateDiagram-v2
  [*] --> DERIVING_CONCEPT: POST /runs
  DERIVING_CONCEPT --> AWAITING_CONCEPT_APPROVAL: phase_derive_concept
  AWAITING_CONCEPT_APPROVAL --> SEARCHING: gates/concept ✓
  SEARCHING --> AWAITING_SOURCE_SELECTION: phase_search
  AWAITING_SOURCE_SELECTION --> EVALUATING: gates/sources ✓ (adopt N)
  EVALUATING --> AWAITING_REPORT_APPROVAL: phase_compose_report
  AWAITING_REPORT_APPROVAL --> COMPLETED: gates/report ✓

  AWAITING_SOURCE_SELECTION --> AWAITING_CONCEPT_APPROVAL: back · revise_concept
  AWAITING_REPORT_APPROVAL --> AWAITING_SOURCE_SELECTION: back · revise_sources

  DERIVING_CONCEPT --> FAILED
  SEARCHING --> FAILED
  EVALUATING --> FAILED
  COMPLETED --> [*]
  FAILED --> [*]
```

---

## D. Retrieval & knowledge sources

Retrieval techniques are **tools inside the loop**, behind interfaces, so a
later evaluation phase can compare them. Public sources sit behind one
`PublicSource` Protocol (the loop never hard-codes arXiv); private ideas sit
behind `IdeasSource`. Reranking is swappable; clustering turns the candidate
pool into a positioning map.

```mermaid
flowchart TB
  subgraph public["Public side — sources/"]
    PB["base.py · PublicSource (Protocol)<br/>name · tool_name · tool_description"]
    AX["arxiv.py<br/>title + abstract + metadata only"]
    WS["web_search.py<br/>(skeleton — Future Work)"]
    PB -.-> AX
    PB -.-> WS
  end

  subgraph private["Private side — ideas/"]
    IW["walker.py · scan vault"]
    IR["reader.py · load Markdown"]
    IS["search.py · keyword search"]
    IW --> IR --> IS
  end

  subgraph retr["retrieval/"]
    RR["rerank.py · make_reranker()<br/>BM25 (default) | Embedding (Voyage)"]
    EM["embedding.py · vectors"]
    DR["directions.py · clustering<br/>positioning map + grouped gate"]
    RC["recall.py · recall@K instrument"]
    RR --> EM
    RR --> DR
  end

  subgraph rep["reports/"]
    RB["builder.py · compose Markdown"]
    LK["linkify.py · citation links"]
    NM["naming.py · report filename"]
    RB --> LK
    RB --> NM
  end

  AX -- candidates --> RR
  RR -- ranked --> DR
  DR -- directions --> GATE2["sources gate (grouped)"]
  RR -- top-K --> RB
  IS -- private snippets --> CONCEPT["concept derivation"]

  EM -. "GAR_RERANKER=embedding" .-> VOY["Voyage API"]

  classDef pub fill:#bbdefb,stroke:#0d47a1,color:#0d2c5e;
  classDef priv fill:#ffe0b2,stroke:#e65100,color:#7a2e00;
  class PB,AX,WS pub;
  class IW,IR,IS priv;
```

---

## E. State & persistence

Run state is durable and **mirrored to DynamoDB** in the cloud (spec scale seam
#3); the large candidate pool is offloaded to S3 so a run record stays small.
The audit trail is append-only JSONL. The implementation is selected by
environment, so local dev and tests run fully in-memory.

```mermaid
flowchart TB
  LOOP(["agent loop"]) --> RSPROTO["RunStore (Protocol)<br/>get · save · list · delete"]
  SEL["make_run_store()<br/>GAR_RUNS_TABLE set?"] --> RSPROTO

  RSPROTO -- "local / tests" --> MEM["InMemoryRunStore<br/>dict per process"]
  RSPROTO -- "AWS" --> DDB["DynamoDbRunStore<br/>table: gar-runs"]
  DDB -- "pool too large" --> S3P["S3 candidate-pool offload"]
  RSPROTO --> CHK["checkpoints.py<br/>resumable snapshots"]

  GOV(["governance"]) --> ALOG["AuditLogger.log(AuditRecord)"]
  ALOG --> ASINK["AuditSink (Protocol)"]
  ASINK -- "local" --> FAS["FileAuditSink<br/>audit.jsonl"]
  ASINK -- "AWS" --> SAS["S3AuditSink<br/>one object/record:<br/>&#123;prefix&#125;/&#123;tenant&#125;/&#123;run&#125;/&#123;ts&#125;-&#123;nonce&#125;-&#123;seq&#125;.json"]

  AR["AuditReader.read_for_run<br/>(tenant, run, since)"] --> ACT["GET /runs/&#123;id&#125;/activity<br/>(polling progress feed)"]
  FAS -.-> AR
  SAS -.-> AR
```

---

## F. AWS infrastructure

Five CDK stacks (Python). Four are **deployed** in `ap-northeast-1`; only the
Workflow stack remains a scaffold. No VPC / NAT in v1. The ACM certificate for
the custom domain must live in `us-east-1` (CloudFront requirement) and is
referenced by ARN so it survives a stack recreate. DNS records at an external
registrar are added by hand (generic — no registrar/domain recorded here).

```mermaid
flowchart TB
  subgraph data["GarDataStack ✅"]
    DDB["DynamoDB · gar-runs"]
    S3S["S3 · run state / pool"]
  end

  subgraph auth["GarAuthStack ✅"]
    POOL["Cognito User Pool<br/>self-signup off"]
    M2M["M2M app client (+ secret)<br/>resource server: gar-api/access"]
    DOM["Hosted UI domain"]
  end

  subgraph backend["GarBackendStack ✅"]
    LAM["Lambda (arm64) + Mangum"]
    FURL["Function URL · NONE + CORS"]
    SEC["Secrets Manager ×2<br/>Anthropic + Voyage keys"]
    IAM["IAM · async self-invoke"]
    LAM --- FURL
  end

  subgraph frontend["GarFrontendStack ✅"]
    S3W["S3 (private) + OAC"]
    CF["CloudFront distribution"]
    BC["Browser app client (PKCE)"]
    CFG["config.json (runtime)<br/>apiUrl + cognito"]
    DNS["custom domain<br/>ACM cert (us-east-1)"]
    S3W --> CF
    CF --> DNS
  end

  subgraph wf["GarWorkflowStack 🚧 scaffold"]
    SFN["Step Functions (future)"]
  end

  LAM --> DDB
  LAM --> S3S
  LAM -. "verify JWT (issuer/JWKS)" .-> POOL
  LAM --> SEC
  CF -- "/* SPA" --> S3W
  CF -- "API calls (Bearer)" --> FURL
  BC -. "issues browser JWT" .-> POOL
  CFG -. "written into" .-> S3W

  ANTH["Anthropic API"]
  VOY["Voyage API"]
  ARX["arXiv API"]
  LAM --> ANTH
  LAM --> VOY
  LAM --> ARX

  classDef done fill:#c8e6c9,stroke:#1b5e20,color:#14401a;
  classDef todo fill:#e0e0e0,stroke:#424242,color:#212121,stroke-dasharray:4 3;
  class data,auth,backend,frontend done;
  class wf todo;
```

---

## G. Authentication & authorization

**One auth path for all three clients** (spec scale seam #7; D-203 / D-206). The
Function URL is auth `NONE`; the real gate is **in-app**. Two things happen on
every protected request:

- **AuthN — who are you?** `get_access_context` (a FastAPI dependency on every
  run/gate/stream route) extracts the `Authorization: Bearer <jwt>` and hands it
  to `CognitoVerifier.verify`, which checks signature (RS256 against the pool's
  JWKS), `issuer`, `exp`, the `client_id` allow-list, and the required scope.
- **AuthZ — what may you touch?** The verified claims become an
  `AccessContext(tenant_id, user_id, role)`. `ToolRegistry.tools_for(ctx)` then
  decides visibility: private idea-tools are in a separate bucket and are
  **omitted entirely** for any role outside `PRIVATE_ROLES` — invisible, not
  merely refused (governance pillar ④).

When no pool is configured (`GAR_COGNITO_ISSUER` unset) the gate is bypassed and
a default-owner context is returned, so local dev and the test suite run open.

```mermaid
flowchart TB
  subgraph clients["Clients"]
    WEB["Web UI (React SPA)<br/>oidc-client-ts"]
    MCPC["gar-mcp (stdio)"]
    CLI["gar CLI"]
  end

  subgraph cog["Cognito User Pool — GarAuthStack + GarFrontendStack"]
    HUI["Hosted UI domain"]
    BC["Browser app client<br/>auth-code + PKCE · no secret"]
    M2M["M2M app client<br/>client_credentials · has secret"]
    RS["Resource server<br/>scope: gar-api/access"]
    TEN["custom:tenant_id attribute"]
    JWKS["JWKS endpoint<br/>/.well-known/jwks.json"]
  end

  %% ── token issuance (AuthN) ──
  WEB == "① Hosted UI sign-in (PKCE)" ==> HUI
  HUI == "② ID / access JWT" ==> WEB
  MCPC == "① client_credentials" ==> M2M
  CLI == "① client_credentials" ==> M2M
  M2M == "② access JWT (scope gar-api/access)" ==> MCPC
  M2M == "② access JWT" ==> CLI
  BC -. "registers browser flow" .-> HUI
  RS -. "defines scope" .-> M2M

  %% ── request ──
  WEB -- "③ Authorization: Bearer JWT" --> FURL
  MCPC -- "③ Bearer JWT" --> FURL
  CLI -- "③ Bearer JWT" --> FURL
  FURL["Lambda Function URL<br/>auth NONE + CORS"] --> DEP

  subgraph lambda["FastAPI on Lambda"]
    DEP["get_access_context (deps.py)<br/>FastAPI dependency on every route"]

    subgraph verify["CognitoVerifier.verify (auth.py) — AuthN"]
      C1["resolve signing key<br/>PyJWKClient → JWKS"]
      C2["jwt.decode · RS256 · issuer · exp"]
      C3["client_id &#8712; allowed ids?"]
      C4["scope contains required scope?"]
      C5["sub present?"]
      C1 --> C2 --> C3 --> C4 --> C5
    end

    AC["AccessContext<br/>tenant_id · user_id = sub · role = owner"]

    subgraph rbac["ToolRegistry.tools_for(ctx) — AuthZ (rbac.py)"]
      PUBB["public bucket<br/>(search_arxiv …) — always visible"]
      PRIVB["private bucket<br/>(search_ideas) — visible only if<br/>role &#8712; PRIVATE_ROLES = &#123;owner&#125;"]
    end
  end

  DEP --> verify
  C5 --> AC
  AC --> rbac
  AC -. "tenant from claim" .-> TEN
  C1 -. "fetch + cache" .-> JWKS

  %% ── failure / disabled ──
  DEP -. "no bearer token → 401" .-> ERR["HTTP 401"]
  verify -. "AuthError → 401" .-> ERR
  DEP == "GAR_COGNITO_ISSUER unset →<br/>default-owner (local dev / tests)" ==> AC

  classDef pub fill:#bbdefb,stroke:#0d47a1,color:#0d2c5e;
  classDef priv fill:#ffe0b2,stroke:#e65100,color:#7a2e00;
  class PUBB pub;
  class PRIVB,TEN priv;
```

### Browser sign-in (authorization-code + PKCE)

The machine clients just POST `client_credentials` and get a token back; the
browser flow is the involved one. `oidc-client-ts` drives the redirect
handshake; the SPA never sees the M2M secret.

```mermaid
sequenceDiagram
  actor U as User
  participant SPA as Web UI (oidc-client-ts)
  participant H as Cognito Hosted UI
  participant API as Lambda (deps + auth.py)

  U->>SPA: open app (no session)
  SPA->>H: redirect — auth request + PKCE challenge
  U->>H: authenticate
  H-->>SPA: redirect back with auth code
  SPA->>H: exchange code + PKCE verifier
  H-->>SPA: ID + access JWT (stored client-side)
  SPA->>API: GET /runs · Authorization: Bearer JWT
  API->>H: fetch JWKS (cached)
  API->>API: verify sig/issuer/exp/client_id/scope → AccessContext
  API-->>SPA: 200 (or 401 if invalid / expired)
```

---

*Generated from the code on 2026-06-23 (auth section added 2026-06-30). When the
architecture changes, update the relevant component diagram here alongside the
code.*
