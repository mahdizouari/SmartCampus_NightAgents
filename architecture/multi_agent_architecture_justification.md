# SmartCampus AI — Multi-Agent Justification, Bounded Control Loop & Strict `BDR` vs `BDV` Architecture

> **Purpose:** Formal English Architectural Defense & Engineering Upgrade aligned with **M. Taoufik Ben Abdallah's** follow-up review (`2026-12-15`)  
> **Scope:** Front-Office **`VISION`** Orchestrator (`StateGraph`), 6 Specialized Sub-Agents (`1.1_Listener`..`1.6_Registrar`), Back-Office **`JARVIS`** (`2.1_Scheduler`..`2.3_Fixer`), Structured **`BDR`** SQL Tools vs Regulatory **`BDV`** Vector RAG (`pgvector`)  
> **Core Principle:** *"VISION talks, JARVIS follows up, humans decide — agents reason inside bounded control loops, structured facts live in PostgreSQL (`BDR`), regulations live in `pgvector` (`BDV`), and every admission decision belongs strictly to a human NAU Responsable."*

---

## 1. Executive Summary & Direct Response to Academic Review

During the Sprint 2 academic follow-up review, **M. Taoufik Ben Abdallah** raised three foundational architectural questions recorded in his review sketch:

1. **Why Multi-Agent instead of a Single Agent?** — If a single LLM agent has tools, why partition the system into **`VISION` + sub-agents** rather than one agent handling everything?
2. **From Naive `LLM + RAG` to True Bounded Agent (`LLM + Control Loop + Tools`)** — A plain `LLM + RAG` pipeline lacks an iterative reasoning/control loop and treats every user question as a document retrieval problem.
3. **Strict Separation Between `BDR` (Relational DB) and `BDV` (Vector DB for Regulations Only)** — Tuition fees, programs, prerequisites, eligibility rules, and dossiers already reside in normalized **PostgreSQL (`BDR`)** tables and must be fetched deterministically via functions/tools (`get_prix` / `get_program_prerequisites_and_fees_tool`, `get_formation` / `get_program_details_tool`, `evaluate_eligibility_tool`), whereas **Vector RAG (`BDV`, `pgvector`)** should be scoped strictly to **institutional regulations and policy documents** (`reglement`, `admission_rules`, `equivalence_grid`, `faq`).

This document provides the rigorous engineering justification for our multi-agent architecture and documents the corresponding codebase upgrades implemented in SmartCampus AI.

---

## 2. Why Multi-Agent (`VISION` Orchestrator + Sub-Agents) vs Single Agent

Replacing a 6-sub-agent architecture with one monolithic LLM agent fails under **security, latency, model capacity, and lifecycle governance** in SmartCampus AI:

| Engineering Dimension | Single Monolithic Agent | SmartCampus Multi-Agent (`VISION` + 6 Sub-Agents + `JARVIS`) | Real Code Enforcement in Repo |
| :--- | :--- | :--- | :--- |
| **1. Least-Privilege RBAC & Anti-IDOR** | One prompt exposes all 12 tools simultaneously (`search`, `upload`, `preinscription`, `QCM`, `slots`). A single prompt injection can invoke privileged state-changing tools anonymously. | Each sub-agent only sees its own minimal `allowed_tools` slice (`SubAgentConfig`), enforced both in OpenAI tool schemas and at runtime in `AgentActionSecurityGuard`. | `backend/app/services/subagent_configs.py`, `DefaultActionGuard` in `agent_tools_service.py` |
| **2. Give-or-Keep Progressive Auth Boundary** | Hard to prove mathematically that anonymous visitors cannot trigger student-only actions when one agent owns all steps. | Steps 1–4 (`1.1_Listener`, `1.2_Librarian`, `1.3_Gatekeeper`, `1.5_Advisor`) have `requires_auth=False`; Steps 6–7 (`1.4_Reader`, `1.6_Registrar`) have `requires_auth=True` and reject unauthenticated actors deterministically. | `SubAgentConfig.requires_auth` + `ANONYMOUS_ALLOWED_TOOL_NAMES` |
| **3. Local `<= 9B` LLM Reliability (`qwen3:8b`)** | Stuffing 12 tool JSON schemas + 6 behavioral rulebooks into one 8B model prompt causes tool confusion, instruction drift, and hallucinations. | `supervisor_router` dispatches **one active sub-agent role prompt + <= 4 relevant tools per turn**, drastically boosting instruction adherence on local 8B hardware. | `to_openai_tools(sub_agent)` + `format_subagent_prompt()` |
| **4. Heterogeneous Model Routing (LLM vs VLM vs Deterministic Code)** | One text LLM cannot parse scanned Tunisian Bac/Licence transcript images or guarantee non-discriminatory eligibility math. | **`1.4_Reader`** wraps a multimodal **VLM** (`qwen2.5vl:7b`), **`1.3_Gatekeeper`** & **`1.5_Advisor`** bind **deterministic code/rules** (`100%` reproducible math), while **`1.1_Listener`** handles STT + Arabizi normalization. | `ComponentImplementationType` (`LLM`, `VLM`, `LLM+rules`, `code+LLM`, `rules`) |
| **5. Synchronous Front-Office vs Asynchronous Back-Office** | Blocking a chat session to schedule timers, reminders (`T-24h`), waitlist slots, and RH escalations creates timeouts and tight coupling. | **`VISION`** (LangGraph `StateGraph`, synchronous chat steps 1–7) never imports **`JARVIS`** (Celery/outbox back-office step 8). Communication is strictly asynchronous via `core.outbox`. | `core.outbox` handoff (`pre-inscription submitted`, `qcm_completed`) |

> **Defense Takeaway:** Our multi-agent design is **NOT** "6 chatbots chatting with each other" (which would multiply latency). It is a **compiled, bounded `StateGraph` supervisor** executing at most **1 specialized sub-agent per user turn**, strictly isolating permissions, modalities (`LLM` / `VLM` / `rules` / `code`), and async lifecycles.

---

## 3. From Naive `LLM + RAG` to Bounded Agent (`LLM + Control Loop + Tools`) & `BDR` vs `BDV` Separation

M. Taoufik highlighted that **naive `LLM + RAG` over all documents** introduces unnecessary noise, wrong prices/numbers from unstructured brochures, and no verification loop. Moving to a **Bounded Agent (`LLM + Control Loop + Tools`)** resolves this cleanly:

```text
Naive RAG:
  User Query --> Embed Query --> Vector Search over ALL Docs --> LLM Stuffing --> Answer (No Verification)

True Agent (M. Taoufik Model):
  User Query --> LLM + Bounded Control Loop (max_iterations <= 2)
                   |
                   +--> [Structured Fact? Prix / Filière / Éligibilité / Créneau]
                   |       ==> BDR (PostgreSQL SQL Functions/Tools: get_prix, get_formation, evaluate_eligibility...)
                   |
                   +--> [Unstructured Policy? Règlement / Bourses / Équivalence / FAQ]
                           ==> BDV (pgvector Hybrid RAG strictly scoped to Regulatory Docs)
```

### 3.1 Strict Data Boundary: `BDR` (Relational) vs `BDV` (Vector)

| Data Type | Canonical Storage | Access Mechanism | Concrete Tools / Filters in SmartCampus AI |
| :--- | :--- | :--- | :--- |
| **Tuition Fees & Installments (`get_prix`)** | **`BDR`** PostgreSQL (`core.program_fee`) | Deterministic SQL query | `get_program_prerequisites_and_fees_tool` |
| **Programs, Curricula & Tracks (`get_formation`)** | **`BDR`** PostgreSQL (`core.program`) | Deterministic SQL query | `list_school_programs_tool`, `get_program_details_tool`, `compare_programs_tool` |
| **Admission Thresholds & Eligibility** | **`BDR`** PostgreSQL (`core.program_prerequisite`) | Deterministic rule engine | `evaluate_eligibility_tool`, `compute_compatibility_score_tool` |
| **Candidate Dossier, VLM Grades & Slots** | **`BDR`** PostgreSQL (`core.candidate*`, `core.slot`, `<school>.*`) | Transactional SQL + `FOR UPDATE` | `get_transcript_extraction_status_tool`, `prefill_preinscription_tool`, `submit_preinscription_tool`, `start_qcm_session_tool`, `list_available_slots_tool` |
| **Regulations, Academic Rules, Scholarships, Equivalences & FAQ** | **`BDV`** PostgreSQL + `pgvector` (`knowledge.chunks` + `core.documents`) | Hybrid RRF + CRAG filtered to `REGULATORY_RAG_CATEGORIES` | `rag_hybrid_search_tool` (`categories=["reglement", "admission_rules", "equivalence_grid", "faq"]`) |

### 3.2 Bounded Agent Control Loop (`run_bounded_control_loop`)

Implemented in `AgentToolDispatcher.run_bounded_control_loop()` (`backend/app/services/agent_tools_service.py`) and wired live into `VisionSupervisor._run_subagent_tools()` (`backend/app/services/vision_supervisor.py`) when `AGENT_BDR_FIRST_ROUTING=True`:

1. **Iteration 1 — BDR-First Selection & Guarded Execution:**
   - The selector inspects the user query and routes structured requests (tuition fees, program catalog, comparison, eligibility, VLM status, QCM, slots) strictly to **`BDR` PostgreSQL SQL tools** (`AGENT_BDR_FIRST_ROUTING=True`), omitting `rag_hybrid_search_tool`.
   - Policy/regulation queries (`is_regulatory_policy_query(message)`) route directly to **`BDV` Vector RAG** with `regulatory_only=True`.
   - Every selected tool call passes through `AgentActionSecurityGuard` (`RBAC`, `Anti-IDOR`, `HITL`).
2. **Control Condition Check:**
   - If **`BDR` SQL tools** return non-empty, verified rows and the query asks no regulatory question, the control loop **terminates cleanly in 1 iteration** (`data_sources_used=("BDR_SQL",)`), avoiding wasted vector latency and noisy brochure chunks.
   - If **`BDR` returns no match** (or the user explicitly asks a cross-cutting regulatory question) and `iterations_executed < AGENT_CONTROL_LOOP_MAX_ITERATIONS` (`2`), Iteration 2 executes **`BDV` Regulatory RAG** (`categories=REGULATORY_RAG_CATEGORIES`).
3. **Output Guardrail Verification (`SA-97`):**
   - Cross-checks every numeric fee/threshold/citation against the retrieved `BDR`/`BDV` evidence (including `RAG_REGULATORY_ONLY` in the SA-61 fallback path) and enforces strict **HITL non-decision compliance** (never `ADMITTED`, `WAITLIST`, `REJECTED`).

---

## 4. `JARVIS` Back-Office Architecture Audit & Justification (Why It Should NOT Be Free LLM Agents)

Unlike `VISION` (interactive, conversational, multilingual front-office), **`JARVIS`** is the **asynchronous back-office follow-up orchestrator (Step 8)** triggered after `PREINSCRIBED` or `QCM_DONE`. Keeping `JARVIS` as an **event-driven hybrid workflow (`code` + bounded `LLM` + `rules`)** rather than a multi-agent LLM conversation directly enforces M. Taoufik's core rule (*"do not put an LLM where deterministic SQL / rules are safer"*):

| `JARVIS` Unit | Technical Type | Implementation Status | Exact Responsibility & Why It Is Designed This Way |
| :--- | :--- | :--- | :--- |
| **`2.1_Scheduler`** | **Pure deterministic `code`** (SQL `BDR`, **zero LLM**) | **Implemented (`SA-83`)** in `backend/app/services/appointment_service.py` | Manages `FREE -> HELD -> BOOKED` interview slots with PostgreSQL `SELECT ... FOR UPDATE`, `UNIQUE(responsable_id, start_time)`, max `reschedules <= 2`, auto `RH` escalation, and `One Owner` (`case_owner`). **Never** an LLM agent, guaranteeing zero double-booking or hallucinated dates. |
| **`2.2_Messenger`** | **Template-bounded `LLM`** | **Sprint 3** (Celery + `core.outbox`) | Sends T-24h / 24h / 48h reminders strictly inside **Human RH-approved templates**, classifies candidate reply intents (`confirm / reschedule / cancel`), and delivers human-signed admission notifications (`idempotency_key` guarded). |
| **`2.3_Fixer`** | **Deterministic `rules` + summary `LLM`** | **Sprint 3** (Celery sweep) | Rules release expired holds and allocate waitlist slots (`15 min` lock for next 3 candidates); LLM is restricted solely to generating a 5-line neutral summary inside `core.rh_ticket` upon escalation (`72h no-reply`, `3rd reschedule`, `NO_SHOW`, `MISMATCH_RH`). |

- **Strict Decoupling (`VISION <-> core.outbox <-> JARVIS`):** `vision_supervisor.py` never imports `appointment_service.py` or any `JARVIS` worker. All handoffs are transactional rows in `core.outbox` (`"pre-inscription submitted"`, `"qcm_completed"`), verified by automated unit tests.
- **No Unnecessary Rewrite Required:** Because `2.1_Scheduler` is already 100 % deterministic SQL code operating on `BDR` (`core.slot`, `core.appointment`) and `2.2_Messenger` / `2.3_Fixer` strictly isolate LLM calls behind templates and rules, converting `JARVIS` into autonomous chatting LLM agents would degrade transactional safety without adding value.

---

## 5. Empirical Live PostgreSQL 16 Audit & Sprint 3 Consolidation Roadmap

A live SQL inspection against our running Docker PostgreSQL 16 database (`smartcampus_db`, 2026-12-15) highlights both what works today and the exact data consolidation scheduled for **Sprint 3**:

| Store | Live Observed Counts (`smartcampus_db`) | Current Coverage & Audit Finding | Sprint 3 Action Plan |
| :--- | :--- | :--- | :--- |
| **`BDR` PostgreSQL (`core.program*`)** | **`16` active programs** (`9` IIT, `4` ISB, `3` ISA), **`16` `program_fee`** rows, **`25` `program_prerequisite`** rows | IIT core engineering/prepa/licence tracks have full SQL pricing & prerequisites; **ISB (`4`) and ISA (`3`)** still have fewer SQL rows than their scraped web docs (`52` ISB, `25` ISA). | Populate full ISB & ISA official programs, fees, and prerequisites into `BDR` SQL tables (`core.program`, `core.program_fee`, `core.program_prerequisite`) validated by school `Responsable`. |
| **`BDV` `pgvector` (`core.documents` / `knowledge.chunks`)** | **`125` indexed documents** (`662` chunks): **`8`** strictly regulatory (`1` `reglement`, `7` `admission_rules`), `58` `programme`, `57` `general_brochure`, `2` `fees_schedule` | Previously, `corpus_indexer_service._infer_category_from_filename()` misclassified `*reglement*` filenames as `admission_rules` and `*bourse*` as `fees_schedule`. Fixed in this upgrade. | After completing `BDR` SQL seeding for ISB/ISA, re-index `BDV` strictly with regulatory/policy documents (`reglement`, `admission_rules`, `equivalence_grid`, `faq`) and remove static brochure/price duplicates from vector search. |
| **Runtime Feature Flags (`config.py`)** | `AGENT_BDR_FIRST_ROUTING=False`, `RAG_REGULATORY_ONLY=False` (safe defaults) | Safe opt-in flags protect 100 % of Sprint 2 regression tests while enabling full M. Taoufik BDR-first / BDV-regulatory mode on demand. | Flip `AGENT_BDR_FIRST_ROUTING=true` and `RAG_REGULATORY_ONLY=true` as production defaults once ISB/ISA `BDR` catalog tables are 100 % populated and verified. |

---

## 6. End-to-End Multi-Agent Architecture Diagram

```mermaid
flowchart TB
    User["Visitor / Candidate (FR · AR · Derja · Arabizi · Voice)"] --> InGuard["input_guardrail (rules: Injection & Off-Topic)"]
    InGuard -->|blocked| BlockedEnd["Safe Deterministic Refusal"]
    InGuard -->|passed| Listener["1.1_Listener (Whisper STT + Arabizi Norm + LID/Intent)"]

    Listener -->|needs_reformulation < 0.45| OutGuard["output_guardrail (SA-97 Grounding + HITL Lock)"]
    Listener -->|confident| Supervisor["VISION Orchestrator (LangGraph StateGraph Router)"]

    Supervisor -->|"Docs & Pricing (1.2_Librarian)"| Loop["Bounded Agent Control Loop (max_iterations <= 2)"]
    Supervisor -->|"Eligibility (1.3_Gatekeeper)"| Gatekeeper["1.3_Gatekeeper (LLM + Rules Tool)"]
    Supervisor -->|"Transcript OCR (1.4_Reader, Auth)"| Reader["1.4_Reader (qwen2.5vl:7b VLM)"]
    Supervisor -->|"Shortlist (1.5_Advisor)"| Advisor["1.5_Advisor (Compatibility Code + LLM)"]
    Supervisor -->|"Dossier & QCM (1.6_Registrar, Auth)"| Registrar["1.6_Registrar (Pre-inscription, QCM, Outbox)"]

    Loop -->|"Structured Facts (Fee / Track / Prereq)"| BDR[("BDR — PostgreSQL SQL Tools\nget_prix / get_formation / slots")]
    Loop -->|"Unstructured Policy Only (if needed)"| BDV[("BDV — pgvector Regulatory RAG\nreglement / admission_rules / equivalence / faq")]

    Gatekeeper --> BDR
    Advisor --> BDR
    Registrar --> BDR
    Registrar -->|"Async Event (core.outbox)"| JARVIS["JARVIS Back-Office (2.1 Scheduler, 2.2 Messenger, 2.3 Fixer)"]

    BDR --> OutGuard
    BDV --> OutGuard
    Reader --> OutGuard
    OutGuard --> Responsable["Human NAU Responsable (Exclusive HITL Decision: ADMITTED | WAITLIST | REJECTED)"]
```

---

## 7. Defense Q&A Script for Jury / M. Taoufik (Ready to Speak)

1. **Q: Why use sub-agents instead of one single agent with all tools?**
   > **Answer:** Because in SmartCampus AI, tools span **public catalog reading**, **unimodal VLM OCR**, **deterministic compatibility math**, and **authenticated candidate state mutations**. Splitting `VISION` into sub-agents guarantees least-privilege tool isolation (`RBAC`), prevents an unauthenticated `VISITOR` from accessing `1.4_Reader` or `1.6_Registrar`, and keeps tool schemas concise (`<= 4` tools per node) so our local 8B model (`qwen3:8b`) executes reliably without prompt bloat.
2. **Q: Do sub-agents talk to each other in slow LLM loops?**
   > **Answer:** No. `VISION` is a compiled LangGraph `StateGraph` supervisor that routes to **at most one sub-agent per user turn**, keeping p95 latency compatible with our `< 4s` interactive target. Front-office `VISION` and back-office `JARVIS` never call each other; they decouple cleanly via `core.outbox`.
3. **Q: Why not pass every document through `LLM + RAG`?**
   > **Answer:** Putting structured prices, curricula, and prerequisites into plain vector chunks risks stale numbers and retrieval noise. We enforce a strict **`BDR` vs `BDV` split**: our bounded Agent Control Loop queries **`BDR` (PostgreSQL SQL tools)** first for deterministic structured data (`get_prix`, `get_formation`, eligibility, slots), and reserves **`BDV` (`pgvector` RAG)** for unstructured regulatory/policy documents (`reglement`, `admission_rules`, `equivalence_grid`, `faq`).
4. **Q: How is the Agent Control Loop bounded against infinite loops or latency spikes?**
   > **Answer:** `run_bounded_control_loop()` enforces `AGENT_CONTROL_LOOP_MAX_ITERATIONS = 2`: Iteration 1 runs `BDR` SQL tools (or `BDV` for explicit policy queries); if `BDR` returns verified grounded data on a non-regulatory query, the loop exits immediately after 1 step. Iteration 2 runs regulatory `BDV` RAG only as a controlled fallback.
5. **Q: Who takes the final admission decision?**
   > **Answer:** Always the human **NAU Responsable** (`school_scope` isolated). Neither `VISION`, any sub-agent tool, nor `JARVIS` can write `ADMITTED`, `WAITLIST`, or `REJECTED`.
6. **Q: Is `JARVIS` also a multi-agent LLM system?**
   > **Answer:** No—by deliberate engineering design. `JARVIS` is an **event-driven asynchronous back-office orchestrator** triggered via `core.outbox`: `2.1_Scheduler` (`SA-83`) is **100 % deterministic SQL `code`** (`SELECT ... FOR UPDATE`, `UNIQUE(responsable_id, start_time)`), `2.2_Messenger` (Sprint 3) will use an **`LLM` strictly bounded by RH-approved templates**, and `2.3_Fixer` (Sprint 3) combines **deterministic waitlist rules + summary-only `LLM`**. Deterministic booking never uses an LLM.
