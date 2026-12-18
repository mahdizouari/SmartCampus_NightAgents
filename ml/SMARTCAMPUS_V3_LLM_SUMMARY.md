# SmartCampus AI — V3 LLM Fine-Tuning & Agentic Architecture Summary

Concise technical summary aligned with the LLM training pipeline (`Phase 1 → Phase 2`, `LoRA / QLoRA`, `GPU / VRAM` optimization) and our implemented SmartCampus AI stack.

---

## 1. LLM Training Phases (Aligned with Architecture)

| Phase | Concept | SmartCampus AI Implementation |
| :--- | :--- | :--- |
| **Phase 1 — SSL** | Self-Supervised Pretraining (*"Comprendre"* language & Transformer structure: **MHA + FFN**) | Base open-weight model **`CohereForAI/aya-expanse-8b`** (pretrained across 23 languages, including French and Arabic). |
| **Phase 2 — SFT + IT** | Supervised Fine-Tuning + Instruction Tuning (`System Prompt + examples` vs. `0-Shot` inference) | **Training (`Few-Shot / SFT`):** `873` curated examples (`830` train / `43` val, including `266` Tunisian Derja & Arabizi pairs) enforcing **Multilingual Input → Always Formal French Output**, `[Source: ...]` RAG grounding, school boundaries, and HITL.<br>**Inference (`0-Shot + RAG`):** English `System Prompt` + dynamic `[CONTEXTE OFFICIEL RAG]` + warm candidate profile memory. |
| **Phase 3 — RLHF / DPO** | Preference alignment *(direct `(prompt, chosen, rejected)` optimization)* | Implemented in **`SmartCampus-Qwen-V4`** (`DPOTrainer`, `beta=0.1`) on top of deterministic runtime guardrails (`guardrail_service.py`) & CRAG verification. |

> **Files:** [`ml/scripts/build_v3_dataset.py`](./scripts/build_v3_dataset.py) · [`ml/scripts/build_v4_dataset.py`](./scripts/build_v4_dataset.py) · [`backend/app/services/guardrail_service.py`](../backend/app/services/guardrail_service.py)

---

## 2. LoRA & QLoRA GPU / VRAM Optimization

- **LoRA (Frozen Base + Low-Rank Adapters):** Base weights $W$ stay **frozen** (🔒); only small rank-$r$ matrices $B \cdot A$ are **trained** (🔓) and added in the forward pass ($h = W x + B A x$).
  - **Rank & Scaling:** `r = 16`, `lora_alpha = 32`, `lora_dropout = 0`, `3` epochs, effective batch size `8` (`2 × 4` gradient accumulation), cosine LR `1.5e-4`.
  - **Target Modules:** Applied across both **MHA** (`q_proj`, `k_proj`, `v_proj`, `o_proj`) and **FFN** (`gate_proj`, `up_proj`, `down_proj`).
- **QLoRA Quantization (`16-bit → 4-bit`):**
  - Standard **16-bit** ($2^{16} = 65{,}536$ values) is quantized to **4-bit NF4** ($2^4 = 16$ levels) so an 8B model fits comfortably in Colab Pro GPU VRAM (`L4 24 GB`).
  - Exported to **`Q5_K_M`** (and `Q4_K_M`) GGUF as **`smartcampus-aya-v3`** for Ollama (`temperature=0.2`, `top_p=0.3`, `repeat_penalty=1.15`, `LLM_MAX_TOKENS=768` — enough headroom for complete multi-track/fee answers without mid-sentence truncation, while `repeat_penalty` and concise prompt rules prevent 8B rambling).

> **Files:** [`ml/colab/04_aya_expanse_v3_qlora_gguf.ipynb`](./colab/04_aya_expanse_v3_qlora_gguf.ipynb) · [`ml/colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb`](./colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb) · [`ml/colab/Modelfile.SmartCampus-Qwen-V4`](./colab/Modelfile.SmartCampus-Qwen-V4) · [`backend/app/core/config.py`](../backend/app/core/config.py)

---

## 3. Agentic System, Memory & 100% Open-Source Stack

- **VISION Supervisor (LangGraph):** Orchestrates **6 sub-agents** (`backend/app/services/vision_supervisor.py` — `VisionSupervisor`, `StateGraph(VisionAgentState)` & HITL `interrupt`/`Command`; state schemas in `backend/app/schemas/agent.py`; sub-agent prompts/configs in `backend/app/services/subagent_configs.py`; architecture specs in `architecture/agent_orchestration.md` & `architecture/multi_agent_architecture_justification.md`):
  - `1.1_Listener` (NLU, Arabizi normalization, embedded dual-model `faster-whisper` STT)
  - `1.2_Librarian` (Bounded Agent Control Loop `max_iterations <= 2`: **`BDR`-first PostgreSQL SQL tools** via `AGENT_BDR_FIRST_ROUTING=True` + **regulatory-only `pgvector` Hybrid RAG & CRAG** via `RAG_REGULATORY_ONLY=True`)
  - `1.3_Gatekeeper` (Profile extraction + deterministic eligibility)
  - `1.4_Reader` (VLM transcript extraction + coherence check)
  - `1.5_Advisor` (Compatibility scoring + track comparison + consolidated BDR catalog)
  - `1.6_Registrar` (Pre-inscription, adaptive QCM, Responsable brief, `Outbox`)
- **3-Tier Memory (`BDR` + `BDV` + Hot):**
  1. **Hot (Redis 7):** Recent dialogue turns & 7-day anonymous `VISITOR` sessions (*Give-or-Keep*).
  2. **Warm (`BDR` — PostgreSQL 16):** Consolidated catalog (**`36` official active programs**: `9` IIT, `24` ISB, `3` ISA; **`10` verified official fees**, `0` placeholders, `0` invented ISB fees; **`45` prerequisites**) plus `CandidateProfile`, grades, and `<= 300`-token rolling summary.
  3. **Long-Term Semantic (`BDV` — `pgvector`):** **`11` strictly regulatory/policy documents (`29` chunks: `reglement`, `admission_rules`)** indexed with `bge-m3` (pruned from the `125`-doc raw scraped corpus via `index_corpus.py --force --regulatory-only --prune-non-regulatory`).
- **100% Self-Hosted Open-Source Models (Zero Consumable APIs):**
  - LLM: `qwen3:8b` (`/no_think`, active `#1`) + `smartcampus-aya-v3` / `SmartCampus-Qwen-V4` (SFT/DPO) | RAG Embeddings: `bge-m3` | VLM OCR: `qwen2.5vl:7b` | STT: embedded `faster-whisper` (`whisper-small` + `TheBiggyBang/whisper-small-tunisian-derja-ct2`).
- **JARVIS & HITL:** Event-driven async back-office triggered via `core.outbox`: `2.1_Scheduler` (pure deterministic SQL `code`, zero LLM), `2.2_Messenger` (template-bounded `LLM`), and `2.3_Fixer` (waitlist `rules` + summary-only `LLM`). Human `NAU Responsable` holds exclusive admission authority (**HITL**: `ADMITTED`, `WAITLIST`, `REJECTED`).

### How LangGraph (`VISION`) Works End-to-End (10-Node `StateGraph`)
```mermaid
flowchart TD
    START([User Message]) --> IG[1. input_guardrail]
    IG -->|Prompt injection / Off-topic| PM
    IG -->|Safe| L1[2. 1.1_Listener<br/>Load memory, detect Arabizi/Derja,<br/>extract facts, classify intent]
    L1 --> SR{3. supervisor_router<br/>VISION picks specialist}
    SR -->|Greeting / General| OG
    SR --> S2[1.2_Librarian<br/>Bounded Control Loop:<br/>BDR SQL -> Regulatory BDV]
    SR --> S3[1.3_Gatekeeper<br/>Eligibility Check]
    SR --> S4[1.4_Reader<br/>VLM Transcript OCR]
    SR --> S5[1.5_Advisor<br/>Compatibility Score]
    SR --> S6[1.6_Registrar<br/>Pre-inscription & QCM]
    S2 & S3 & S4 & S5 & S6 --> OG[4. output_guardrail<br/>HITL + Safety Check]
    OG --> PM[5. persist_memory<br/>Save to Redis & PostgreSQL]
    PM --> END([Final Reply / SSE Stream])
```
1. **`input_guardrail`:** Blocks prompt injections or out-of-scope traps before calling any LLM.
2. **`1.1_Listener`:** Loads Redis hot turns + PostgreSQL profile facts, normalizes Arabizi/Derja, extracts grades/diplomas, and classifies intent.
3. **`supervisor_router`:** Routes the turn to the **one** specialist sub-agent (`1.2_Librarian` .. `1.6_Registrar`).
4. **Specialist + `output_guardrail`:** Runs tools (Bounded Control Loop: **`BDR`** SQL first, **`BDV`** regulatory RAG when needed, VLM OCR), generates/streams the reply, triggers LangGraph `interrupt()` if auth/human confirmation is required, and enforces `SA-97` grounding + HITL safety.
5. **`persist_memory`:** Saves the new turn and updated profile facts back to Redis and PostgreSQL.

### Agent Types Used (Hybrid Multi-Agent Graph Taxonomy)
| Agent Type | Status | Role in SmartCampus AI |
| :--- | :---: | :--- |
| **Graph / Workflow Agent** | **Core** | 10-node compiled LangGraph `StateGraph(VisionAgentState)` (`vision_supervisor.py`). |
| **Router Agent** | **Active** | `supervisor_router` routes each turn to the single competent specialist (`1.1`..`1.6`). |
| **Multi-Agent System** | **Active** | `VISION` (6 front-office specialists) + `JARVIS` (`2.1_Scheduler` via `core.outbox`). |
| **Tool-Using Agent** | **Active** | `run_bounded_control_loop (max_iterations <= 2)`: `BDR` SQL tools (`get_prix`, `get_formation`, eligibility, scoring, slots) + regulatory `BDV` `pgvector` RAG, `qwen2.5vl:7b` OCR, QCM. |
| **Human-in-the-Loop (HITL)** | **Active** | LangGraph `interrupt()`/`Command` + exclusive human `NAU Responsable` admission authority. |
| **Reflection / Evaluator** | **Active / Bounded** | Bounded Control Loop (Iteration 1 `BDR` check -> Iteration 2 `BDV` fallback) + `SA-97` `output_guardrail` + CRAG gate. |
| **ReAct / Planner-Executor** | **Excluded** | Intentionally avoided to keep admissions bounded, deterministic, and hallucination-free. |

> **Files:** [`backend/app/services/vision_supervisor.py`](../backend/app/services/vision_supervisor.py) · [`backend/app/services/agent_tools_service.py`](../backend/app/services/agent_tools_service.py) · [`backend/app/schemas/agent.py`](../backend/app/schemas/agent.py) · [`backend/app/services/subagent_configs.py`](../backend/app/services/subagent_configs.py) · [`backend/app/services/llm_service.py`](../backend/app/services/llm_service.py) · [`backend/app/services/orientation_journey_service.py`](../backend/app/services/orientation_journey_service.py) · [`backend/app/services/redis_service.py`](../backend/app/services/redis_service.py) · [`architecture/agent_orchestration.md`](../architecture/agent_orchestration.md) · [`architecture/multi_agent_architecture_justification.md`](../architecture/multi_agent_architecture_justification.md)

---

## 4. RAG Chunking Strategy & Recommendations

- **Method Used:** **Structure-Aware Recursive + Contextual Chunking** (`backend/app/services/chunking_service.py`):
  - **Size & Overlap:** `512` tokens (`64`-token overlap / `12.5%`, min `40` tokens) with multilingual BPE-calibrated estimation (French, Arabic/Derja, English).
  - **Structure Preservation:** Splits along headings, paragraphs, **tables**, and **prerequisite/admission rules** (never cutting a table row or rule mid-sentence).
  - **Contextual Headers:** Prefixes each chunk with `[École: ... | Document: ... | Section: ...]` + program codes (`GLID`, `SDIA`, `ARSI`, `MBA`, etc.) for `bge-m3` (1024d) + BM25 hybrid retrieval.
- **Why:** Keeps fees/prerequisites attached to their program, prevents IIT/ISB/ISA cross-leakage, and fits top `4–5` chunks within the 8B LLM's `<= 1500`-token RAG budget.
- **Metadata Pre-Filtering (Problem & Solution):**
  - **Problem:** Searching all `125` docs globally lets unrelated chunks (e.g., IIT or *"Vie étudiante"*) steal Top-5 slots, while a strict hard filter can return `0` hits on vague or cross-school queries (*"amakhir ISB wela IIT?"*).
  - **Solution:** Tag every chunk with `school` (`iit`, `isb`, `isa`, `nau_common`) + `topic` (`fees`, `programs`, `prerequisites`, `campus_life`), pre-filter inside the detected bucket first, and automatically widen to `all` if the CRAG top score is `< 0.55`.
- **Next-Step Recommendations:**
  1. Emit one **Key-Facts Card chunk** per program page combining header fees (`778 DT`/`776 DT`) and footer registration fees (`800 DT`/`800 €`).
  2. Strip raw metadata tags (`Section: Organisation`) before LLM generation while keeping them in the vector/BM25 index.
  3. Enable **`BAAI/bge-reranker-v2-m3`** (`RERANKER_ENABLED=True`) to rerank top-15 RRF hits down to top-5.

### Semantic Similarity, Word Filtering & Hybrid Retrieval (`rag_retrieval_service.py` + `arabizi_normalizer.py`)
1. **Word Filtering & Normalization:**
   - **Stopword Filtering (`_CONVERSATIONAL_STOPWORDS`):** Strips conversational noise (`bonjour`, `bellehi`, `3aslema`, `est-ce que`, `شنوة`, `بربي`, `les`, `des`) while keeping academic keywords and numbers.
   - **Script & Accent Normalization:** Applies Unicode `NFKD` accent folding (`é` → `e`) for lookup, normalizes Arabic Alef (`أ/إ/آ` → `ا`), and strips Arabic prefixes (`ال`, `ب`, `ل`, `و`).
   - **Acronym Protection & Dialect Expansion:** Preserves `Bac+3`, `L1–L3`, `GLID`, `ARSI`, `SDIA`, `IIT`, `ISB`, `ISA`, and expands Arabizi/Derja phrases (`genie info`, `الهندسة الإعلامية`, `معاليم الدراسة`) into French academic anchors.
2. **Dense Cosine (`BAAI/bge-m3` 1024d) vs. BM25 Sparse (`to_tsvector`):**
   - **Dense Cosine (Meaning Search):** Encodes query and chunk into 1024-dim vectors ($\text{sim}(\vec{q}, \vec{d}) = \frac{\vec{q} \cdot \vec{d}}{\|\vec{q}\| \, \|\vec{d}\|}$) so synonyms and cross-lingual queries (*"معاليم الدراسة"* ↔ *"frais de scolarité"*) still match.
   - **BM25 / Sparse FTS (Exact Keyword Search):** Matches exact words, acronyms, and numbers (`GLID`, `ARSI`, `778 DT`, `234 €`) that dense embeddings can blur.
3. **Hybrid RRF Fusion & CRAG Gate:** Combine **Dense Cosine (`0.55`)** + **BM25 Sparse (`0.45`)** using Reciprocal Rank Fusion ($\text{RRF}(d) = \sum \frac{w_i}{60 + \text{rank}_i(d)}$), then classify top-5 hits (`>= 0.55` `GROUNDED`, `0.25–0.55` `LOW_CONFIDENCE`, `< 0.25` `NO_MATCH`).

### Synthèse Orale (FR) : Embedding, RAG, Chunking & Architecture `BDR` vs `BDV` (Suivi M. Taoufik)
- **Architecture Multi-Agent & Boucle de Contrôle Bornée :** **`VISION`** (`StateGraph` borné, 1 seul sous-agent actif par tour pour l'isolation `RBAC` / *Give-or-Keep* / schémas `<= 4` outils pour `qwen3:8b`) orchestre les outils via `run_bounded_control_loop()` (`max_iterations <= 2`, `AGENT_BDR_FIRST_ROUTING=True`), tandis que **`JARVIS`** reste un back-office asynchrone piloté par événements (`core.outbox`, `2.1_Scheduler` 100 % code SQL déterministe). Voir [`architecture/multi_agent_architecture_justification.md`](../architecture/multi_agent_architecture_justification.md).
- **Type d'Embedding :** **Dense Multilingue (`BAAI/bge-m3`, 1024 dimensions)** — encode le sens des phrases en français, arabe, derja et anglais dans le même espace vectoriel (permettant au cross-lingue *"معاليم الدراسة"* ↔ *"frais de scolarité"* de matcher).
- **Type de RAG :** **RAG Hybride + CRAG (Corrective RAG)** — combine **Dense Cosinus (55 %)** pour le sens + **Sparse BM25 (45 %)** pour les mots/sigles exacts (`GLID`, `ARSI`, `776 DT`) via **RRF**, strictement filtré aux **documents réglementaires** (`RAG_REGULATORY_ONLY=True` : `reglement`, `admission_rules`, `equivalence_grid`, `faq`) avec une **porte CRAG** (`>= 0.55` fiable, `0.25–0.55` prudence, `< 0.25` refus d'inventer).
- **Type de Chunking :** **Récursif sensible à la structure + En-têtes contextuels** (`512` tokens, *overlap* `64` tokens / `12,5 %`) — respecte titres, paragraphes, tableaux et règles d'admission, et préfixe chaque chunk par `[École | Document | Section]`.
- **Séparation stricte `BDR` (PostgreSQL SQL) vs `BDV` (`pgvector` réglementaire) :**
  | `BDR` — Base Relationnelle (PostgreSQL SQL) | `BDV` — Base Vectorielle (`pgvector` + BM25) |
  | :--- | :--- |
  | Données **structurées et vérifiées** (`36` programmes IIT/ISB/ISA, `10` tarifs officiels publiés, `45` prérequis, notes VLM, créneaux d'entretien, statut dossier). | Données **non structurées réglementaires uniquement** (`11` documents officiels / `29` chunks : règlements intérieurs, bourses, procédures d'admission, équivalences, FAQ). |
  | Interrogée **en priorité** par outils déterministes (`get_prix`, `get_formation`, `evaluate_eligibility_tool`, `list_school_programs_tool`) — `0` tarif ISB inventé. | Réservée aux questions de règlements/procédures et au fallback contrôlé (Iteration 2) après nettoyage des `117` brochures/fiches non réglementaires. |
  > *« Le `BDR` PostgreSQL porte toute la vérité structurée et tarifaire via des fonctions/outils déterministes (`LLM + Control Loop + Tools`), tandis que la `BDV` `pgvector` est dédiée exclusivement aux textes réglementaires officiels. »*

> **Files:** [`backend/app/services/chunking_service.py`](../backend/app/services/chunking_service.py) · [`backend/app/services/rag_retrieval_service.py`](../backend/app/services/rag_retrieval_service.py) · [`backend/app/services/rag_qa_service.py`](../backend/app/services/rag_qa_service.py) · [`backend/app/services/arabizi_normalizer.py`](../backend/app/services/arabizi_normalizer.py) · [`backend/scripts/scrape_nau_corpus.py`](../backend/scripts/scrape_nau_corpus.py) · [`backend/scripts/index_corpus.py`](../backend/scripts/index_corpus.py)

---

## 5. Evaluation Snapshot (Real Observed Results)

- **V3 Regression Eval (`v3_regression_eval.json`, 10 V2 failure cases on Colab):** `10/10` zero script bleed (`bleed=false`), `10/10` zero `el 7a9` loops (`loop=false`).
- **SA-34 Dialect & Arabizi Pipeline (85 cases):** `100.0%` language detection, `97.6%` overall intent accuracy (`93.3%` Arabizi intent, `100.0%` trap handling).
- **Live 5-Metric Stress Benchmark (`v3_live_metrics_report.md`, `N=25`, `smartcampus-aya-v3` over Pinggy, 2026-12-12):**
  - **Hallucination Rate:** **`8.0%`** (`0.0%` on Derja, English, Fusha; `20.0%` on Arabizi/French ISB boundary fee leak)
  - **Exact Match:** **`32.0%`** (`60.0%` on English, `40.0%` on French, `20.0%` on Arabizi/Derja/Fusha)
  - **Faithfulness (avg):** **`0.538`** (`0.78` on English, `0.66` on French)
  - **Relevance / Pertinence (avg):** **`0.6455`**
  - **Latency:** avg **`12,522.6 ms`** (p50: `11,733 ms`, p95: `27,764.8 ms` via remote Pinggy tunnel)

> **Files:** [`ml/eval/v3_live_metrics_report.md`](./eval/v3_live_metrics_report.md) · [`ml/eval/model_comparison_3way.md`](./eval/model_comparison_3way.md) · [`ml/scripts/evaluate_v3_metrics.py`](./scripts/evaluate_v3_metrics.py) · [`ml/scripts/compare_3_models.py`](./scripts/compare_3_models.py)

---

## 6. 3-Model Comparison, `SmartCampus-Qwen-V4` & SSE Streaming

- **Head-to-Head Benchmark (`30` cases + `EVAL-CORR-01`, `2026-12-14`):**
  | Model | Composite (/100) | Hallucination | Exact Match | Faithfulness | Relevance | FR-Only | Follow-Up (`?`) |
  | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
  | `smartcampus-aya-v3` *(Aya SFT)* | 63.66 | 6.67% | 46.67% | 0.6578 | 0.7360 | 86.67% | 3.33% |
  | `ministral-3:8b` *(zero-shot)* | 67.02 | 6.67% | 43.33% | 0.6743 | 0.7745 | 86.67% | 66.67% |
  | `smartcampus-qwen-v4.0` *(830 legacy rows)* | 62.68 | 6.67% | 40.00% | 0.6824 | 0.7310 | 96.67% | 3.33% |
  | `smartcampus-qwen-v4.1` *(123 RAG + 64 DPO)* | 73.23 | 6.67% | 53.33% | 0.7563 | **0.7913** | 96.67% | 73.33% |
  | **`qwen3:8b` *(base + our RAG/prompts, #1)*** | **77.90** | **0.0%** | **60.00%** | **0.8160** | 0.7831 | **96.67%** | **80.00%** |
- **Production Model Decision:** **`qwen3:8b`** (`/no_think`, Apache 2.0, 32K–128K context) is the active production model (`0.0%` hallucination, `77.90/100`), while **`V4.0 → V4.1` (`+10.55` pts)** proved RAG-grounded SFT+DPO data quality over legacy data. Next ROI focus is **Option B (Dialect-Bridge Adaptive CRAG)** + **Two-Component Retriever/Generator Eval**.
- **Word-by-Word SSE Streaming:** Backend `POST /api/v1/chat/stream` streams Ollama tokens in real time to the Next.js chat UI (`LLM · <model>` vs `Template · <id>` badge).

> **Files:** [`backend/app/api/v1/endpoints/chat.py`](../backend/app/api/v1/endpoints/chat.py) · [`backend/app/services/llm_service.py`](../backend/app/services/llm_service.py) · [`frontend/src/services/chat-service.ts`](../frontend/src/services/chat-service.ts) · [`frontend/src/components/chat/ChatContainer.tsx`](../frontend/src/components/chat/ChatContainer.tsx) · [`frontend/src/components/chat/ChatMessageItem.tsx`](../frontend/src/components/chat/ChatMessageItem.tsx) · [`ml/colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb`](./colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb)

---

## 7. Improvements & Engineering Log
For the complete, chronological log of **Problems → Root Causes → Solutions → Measurable Improvements** (including **1.1–1.13** V3/V4/SSE/VLM, **1.14** M. Taoufik Multi-Agent & Bounded Control Loop `BDR` vs `BDV` alignment, **1.15** embedded dual-model `faster-whisper` STT & localized Voice UX, and **1.16** full `36`-program NAU BDR consolidation & `11`-doc regulatory BDV pruning for Issue #159), see:
- [`ml/IMPROVEMENTS_LOG.md`](./IMPROVEMENTS_LOG.md)
- [`architecture/multi_agent_architecture_justification.md`](../architecture/multi_agent_architecture_justification.md) *(formal M. Taoufik defense, `BDR` vs `BDV` boundary, `JARVIS` audit & Mermaid diagram)*
- [`ml/HANDOFF_QWEN_V4.md`](./HANDOFF_QWEN_V4.md) *(complete state & next steps for `SmartCampus-Qwen-V4`)*
