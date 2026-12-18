# SmartCampus AI — Problems, Solutions & Improvements Log

Central engineering log of every diagnosed issue, root cause, implemented fix, and planned next improvement across the SmartCampus LLM, RAG, Voice, and UI stack.

---

## 1. Completed Improvements

### 1.1 V2 → V3 Fine-Tune Policy Shift (Multilingual Input → Always Formal French Output)
- **Problem:** V2 (`smartcampus-aya-v2`) tried to reply in Arabizi/Derja when the user wrote in Arabizi/Derja, causing mixed/broken Arabic-French outputs and low factual precision.
- **Root Cause:** Base/V2 training data and system prompts instructed the model to mirror Tunisian Arabizi/Derja on output, while official NAU documents are in French.
- **Solution:**
  - Switched V3 (`CohereForAI/aya-expanse-8b` QLoRA, 3 epochs) to **Multilingual Input (French, Arabic, Derja, Arabizi, English) → Always Formal French Output**, with an English system prompt (`ml/colab/Modelfile.smartcampus-aya-v3`).
  - Built a clean `873`-row dataset (`830` train / `43` val, including `266` verified Derja/Arabizi rows, `0` parenthetical noise) via `ml/scripts/build_v3_dataset.py`.
- **Improvement:** Clean, consistent formal French responses across all input languages; English live eval reached `60%` Exact Match, `0%` Hallucination, and `0.78` Faithfulness (`N=25`).

### 1.2 Multi-School Official NAU Corpus Expansion (IIT + ISB + ISA)
- **Problem:** Initial RAG corpus lacked complete ISB and ISA program/fee pages, causing `NO_MATCH` refusals on ISB/ISA queries.
- **Root Cause:** Only IIT markdown docs were indexed in `pgvector` (`knowledge.chunks`).
- **Solution:** Built and ran `backend/scripts/scrape_nau_corpus.py` against official NAU websites, producing **125 official docs** (`iit/`: 42, `isb/`: 52, `isa/`: 25 including `iit-isa-architecture-fees.md`, `nau_common/`: 6) and re-indexed `pgvector`.
- **Improvement:** Full multi-school RAG coverage (`IIT`, `ISB`, `ISA`) without relying on demo seed placeholders.

### 1.3 Prompt, Rule & UI Attribution Alignment (`LLM_FORCE_FRENCH_OUTPUT`)
- **Problem:** System prompts contained conflicting language instructions ("reply in the user's dialect" vs "always reply in French"), RAG injected too many noisy chunks, and UI messages didn't distinguish live LLM replies from deterministic templates.
- **Root Cause:** Legacy Sprint 1/2 dialect-mirroring rules remained active in `vision_supervisor.py` and `subagent_configs.py`, and `ChatMessageItem.tsx` had no model/template badge.
- **Solution:**
  - Added `LLM_FORCE_FRENCH_OUTPUT=True` across `config.py`, `llm_service.py`, `subagent_configs.py`, `guardrail_service.py`, `orientation_journey_service.py`, `rag_qa_service.py`, and `llm_benchmark_service.py`.
  - Set `LLM_MAX_TOKENS=384` for concise replies, capped RAG context to top-5 chunks, and isolated chat history on direct factual queries (`FEE_AND_SCHOLARSHIP_INFO`, `ADMISSION_REQUIREMENTS`).
  - Added `LLM · <model>` vs `Template · <id>` badge in `frontend/src/components/chat/ChatMessageItem.tsx`.
- **Improvement:** Zero contradictory prompt rules, concise answers, and immediate visibility into whether the LLM or a deterministic template answered.

### 1.4 Colab Serving, SSD Copy & Tunnel Resilience
- **Problem:** Colab Ollama `install.sh` failed without `zstd`, GGUF loading timed out over Google Drive FUSE (`120s`), `bge-m3` timed out with `OLLAMA_KEEP_ALIVE=-1`, and `trycloudflare.com` hit HTTP `429` rate limits.
- **Root Cause:** Slow Drive FUSE I/O, VRAM eviction conflict, and unauthenticated Cloudflare Quick Tunnel throttling.
- **Solution:** Updated `ml/colab/04_aya_expanse_v3_qlora_gguf.ipynb` (Cell 7) to install `zstd`, copy GGUF to `/tmp/` SSD, set `OLLAMA_KEEP_ALIVE=30m` + `OLLAMA_MAX_LOADED_MODELS=3`, warm up `smartcampus-aya-v3`, `bge-m3`, `qwen2.5vl:7b`, and `faster-whisper large-v3` (with SmartCampus `initial_prompt`), and fall back to Pinggy SSH tunnel (`*.free.pinggy.net`) when Cloudflare returns `429`.
- **Improvement:** Reliable one-cell Colab GPU serving for LLM + Embeddings + VLM + Whisper STT.

### 1.5 Part A — Template Hijack Removal, Arabizi Average Fix & Cross-Lingual RAG Expansion
- **Problem:**
  1. Orientation turns (`bac math w nheb nagra info`, `moyenne mte3i 12`) were hijacked by `Template · sa74-orientation-journey-v1` and `smartcampus-clarification-fallback-v1`, bypassing `smartcampus-aya-v3`.
  2. `"moyenne mte3i 12"` was not parsed, leaving the stale cached average (`15.00/20`) active.
  3. Arabic/Arabizi queries (`الهندسة الإعلامية`, `genie info`) retrieved wrong tracks (`Génie Industriel` instead of `Génie Informatique`).
- **Root Cause:**
  1. `vision_supervisor.py` short-circuited directly to deterministic template strings even when a live LLM + `LLM_FORCE_FRENCH_OUTPUT` were enabled.
  2. `_AVERAGE_PATTERNS` in `orientation_journey_service.py` didn't allow Tunisian possessives (`mte3i`, `mta3i`, `ta3i`) between `moyenne` and the number.
  3. `arabizi_normalizer.py` lacked phrase-level expansions for `الهندسة الإعلامية` / `genie info` / `الهندسة المعمارية` / `معاليم الدراسة`.
- **Solution:**
  - Updated `_AVERAGE_PATTERNS` in `backend/app/services/orientation_journey_service.py` to match `mte3i`/`mta3i`/`ta3i`/`mo3adli`.
  - Updated `backend/app/services/vision_supervisor.py` so when `LLM_FORCE_FRENCH_OUTPUT=True` and a live LLM is active, clarification turns and SA-79 orientation evaluations flow through `smartcampus-aya-v3` (passing the grounded shortlist as context while keeping deterministic behavior when `LLM_FORCE_FRENCH_OUTPUT=False` or in mock tests).
  - Added `_ACADEMIC_PHRASE_EXPANSIONS` and new Derja/Arabic entries in `backend/app/services/arabizi_normalizer.py`.
- **Improvement:** `smartcampus-aya-v3` responds naturally in French with updated grades (`12/20`) and higher cross-lingual RAG recall for Arabic/Arabizi queries.

### 1.6 Part B — Word-by-Word Token Streaming (SSE)
- **Problem:** Users waited `12–15s` staring at a blank loading state before seeing the full reply, hurting perceived responsiveness.
- **Root Cause:** Both `POST /api/v1/chat/message` and `ChatContainer.tsx` waited for the entire Ollama completion before returning/rendering.
- **Solution:**
  - Added `_call_openai_compatible_api_stream` and `stream_chat_reply` in `backend/app/services/llm_service.py` + `stream_callback` hook in `vision_supervisor.py`.
  - Exposed `POST /api/v1/chat/stream` (`text/event-stream`) in `backend/app/api/v1/endpoints/chat.py`.
  - Added `chatService.sendMessageStream(...)` in `frontend/src/services/chat-service.ts` and incremental token rendering in `frontend/src/components/chat/ChatContainer.tsx` (with automatic fallback to `sendMessage`).
- **Improvement:** Immediate word-by-word typing effect in the UI as tokens stream from Ollama.

### 1.7 Fix Mid-Sentence `"..."` Truncation & Raise `LLM_MAX_TOKENS` to `768`
- **Problem:** Multi-part answers (e.g., listing Génie Informatique tracks + Tunisian/international fees) were occasionally cut off mid-sentence with `"..."`.
- **Root Cause:**
  1. `_build_messages` in `backend/app/services/llm_service.py` truncated prior assistant turns in chat history at `250` chars with `"... "`, causing the 8B model to mimic `"..."` mid-sentence truncation in-context.
  2. `LLM_MAX_TOKENS=384` (and `1.1_Listener` `max_tokens=512`) was too tight for multi-track + fee explanations.
- **Solution:**
  - Raised the history assistant-turn cap in `backend/app/services/llm_service.py` to `900` chars and trimmed at the last complete sentence boundary without appending `"..."`.
  - Raised `LLM_MAX_TOKENS` to `768` in `backend/app/core/config.py`, `.env`, and `1.1_Listener` in `backend/app/services/subagent_configs.py`.
- **Improvement:** Complete, uninterrupted answers without artificial `"..."` cutoffs.

### 1.8 Complete Catalog Injection, Whole-Sentence Arabizi Gloss, Anti-Repetition, Premise/User Correction & Agentic Follow-Ups
- **Problem (observed across 5 live UI screenshots):**
  1. `build_low_confidence_disclaimer` appended Arabizi `"Mola7dha: el ma3loumet hedhi..."` even when `LLM_FORCE_FRENCH_OUTPUT=True`.
  2. Program-listing queries (`quelles sont les cycles ing dans iit`, `behi tarali chfama f iit?`) omitted most active filières because of a `max 3 bullets` prompt cap and missing full PostgreSQL catalog injection.
  3. Partial Arabizi understanding (`behi esma3ni famechi cycle ing f isb?`, `behi fama f isa?`) missed conversational/interrogative tokens (`behi`, `esma3ni`, `famechi`, `tarali`, `chfama`, `f`, `ing`) and failed to correct false user premises (Cycle Ingénieur does not exist at ISB).
  4. The 8B model copy-pasted the exact same previous RAG paragraph across turns (`behi fama f isa?` repeating `Cycle Ingénieur ARSI` from ISB/IIT) and ignored user corrections (`ghalet`, `nsit`).
  5. Responses did not proactively end with an agentic follow-up question.
- **Root Cause:** Missing `LLM_FORCE_FRENCH_OUTPUT` check in `build_low_confidence_disclaimer`; ISA catalog lookup defaulted to `"all"`; Arabizi lexicon lacked conversational glue words; stale assistant RAG paragraphs remained in history on `INQUIRE_PROGRAMS` turns; low `top_p=0.3` / `frequency_penalty=0.2` encouraged verbatim repetition.
- **Solution:**
  - Guarded `build_low_confidence_disclaimer` (`backend/app/services/rag_qa_service.py`) with `settings.LLM_FORCE_FRENCH_OUTPUT`.
  - Expanded `arabizi_normalizer.py` (`behi`, `esma3ni`, `famechi`, `tarali`, `chfama`, `f`, `ing`, `ghalet`, `nsit`, `na9es`, `cycle ing`, `el kol`) and injected `[INTERPRÉTATION MOT-À-MOT DE LA QUESTION]` into `_build_messages`.
  - Added `_is_program_catalog_listing_query`, `_infer_catalog_school_scope`, and school-boundary warnings to `_load_school_catalog_fallback_chunks` in `vision_supervisor.py` so **all** active PostgreSQL programs for the targeted school (`IIT`, `ISB`, `ISA`, or `all`) are prepended to RAG context.
  - Added `_USER_CORRECTION_RE` (`[CORRECTION UTILISATEUR DÉTECTÉE]`), dropped stale assistant RAG history on `INQUIRE_PROGRAMS` and correction turns, raised `LLM_TOP_P=0.45` and `LLM_FREQUENCY_PENALTY=0.35`, and instructed VISION to list all matching programs, correct false user premises (IIT vs ISB vs ISA), and end every informative reply with 1 proactive French follow-up question.
- **Improvement:** Zero Arabizi disclaimer leakage, full school catalog coverage, accurate premise/user corrections, varied non-repetitive phrasing, and proactive agentic follow-ups.

### 1.9 3-Model Head-to-Head Benchmark & Migration to `qwen3:8b` / `SmartCampus-Qwen-V4`
- **Problem:** `smartcampus-aya-v3` (8K context, 2024 Aya-Expanse-8B) still lagged on strict RAG grounding, premise correction, and proactive follow-ups (`3.33%` follow-up rate).
- **Root Cause:** Older 8K-context base model (`CC-BY-NC-4.0`) with weaker instruction-following compared to newer 2025 `<= 9B` open-weight models.
- **Solution:**
  - Ran a 30-case + multi-turn correction live head-to-head benchmark (`ml/scripts/compare_3_models.py`, results in `ml/eval/model_comparison_3way.md`):
    - **`qwen3:8b` (zero-shot):** **76.99/100** composite (`0.0%` Hallucination, `56.67%` EM, `0.811` Faithfulness, `96.67%` FR-Only, `86.67%` Follow-Up, `PASS` Correction).
    - **`ministral-3:8b` (zero-shot):** **67.02/100** (`6.67%` Hallucination, `43.33%` EM, `0.6743` Faithfulness, weak on Arabic Fusha `33.33%` EM / `50%` FR-Only).
    - **`smartcampus-aya-v3` (fine-tuned):** **63.66/100** (`6.67%` Hallucination, `46.67%` EM, `0.6578` Faithfulness, `3.33%` Follow-Up).
  - Switched active default in `backend/app/core/config.py`, `.env`, and `llm_benchmark_service.py` to `qwen3:8b` (Apache 2.0, `/no_think` + `reasoning_effort="none"` enabled for `qwen3`, `smartcampus-qwen`, and `smartcampus-vision` in `llm_service.py`), while preserving all historical Aya files intact.
  - Built the dedicated **`SmartCampus-Qwen-V4`** (`Qwen/Qwen3-8B` QLoRA SFT + Phase 3 DPO) pipeline (`ml/scripts/build_v4_dataset.py`, `ml/colab/Modelfile.SmartCampus-Qwen-V4`, `ml/colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb`).
- **Improvement:** `+13.33` composite points and `0.0%` hallucination immediately with `qwen3:8b`, plus a clean Apache 2.0 `SmartCampus-Qwen-V4` SFT+DPO fine-tuning path to boost Tunisian Derja EM (`33.3%` → `75%+`).

### 1.10 V4.0 Overfitting Diagnosis & `SmartCampus-Qwen-V4.1` Pure RAG-Grounded + 60-Pair DPO
- **Problem:** First `smartcampus-qwen-v4` SFT run scored `62.68/100` (vs zero-shot `qwen3:8b` `76.99/100`) because follow-ups collapsed (`86.67% → 3.33%`) and Arabizi/Fusha regressed, even though **Tunisian Derja EM doubled (`33.33% → 66.67%`, Relevance `0.9222`)** and latency dropped to `4.36s`.
- **Root Cause:** `99%` of V4.0 SFT (`830/838` rows) came from legacy non-RAG V3 Aya data lacking `[CONTEXTE OFFICIEL RAG]` and follow-up questions, combined with `lr=1.5e-4` and only `3` DPO pairs (`DPO loss = 0.693`, no-op).
- **Solution:**
  - Rebuilt `ml/scripts/build_v4_dataset.py` as **V4.1**: `100%` pure RAG-grounded SFT (`123` train / `22` val, `0` Arabic/Arabizi output leaks, `100%` proactive French follow-up `?`) + **`60` Phase 3 DPO preference pairs** (`smartcampus_v4_dpo.jsonl`).
  - Updated `ml/colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb`: gentle `lr=5e-5` (Cell 4), `batch=2, grad_accum=2` for 60-pair DPO (Cell 5), and `V4_SYSTEM_PROMPT` + `repetition_penalty=1.15` in Cell 6 regression eval.
- **Improvement:** Preserves Qwen3's `0%` hallucination and proactive follow-ups while locking in the `+33%` Tunisian Derja gain and `~4.3s` speed.

### 1.11 V4.1 Live Benchmark & Production Model Decision (`qwen3:8b` Confirmed #1)
- **Problem:** Needed empirical proof comparing `smartcampus-qwen-v4.1` (123 RAG rows + 64 DPO pairs) against base `qwen3:8b` (`77.90/100`), plus why latency rose (`23–36s`) when 4 models were loaded simultaneously in Colab VRAM.
- **Root Cause:** V4.1 improved dramatically over V4.0 (`62.68 → 73.23`, Follow-Up `3.33% → 73.33%`, highest Relevance `0.7913`), but `v4.1` still over-helpfully quoted IIT fees on 2 ISB-trap queries (`EVAL-ARZ-03`, `EVAL-EN-03`), whereas base `qwen3:8b` + our RAG/prompts hit **`0.0%` Hallucination**, **`60.0%` EM**, **`0.816` Faithfulness**, and **`80.0%` Follow-Up**.
- **Solution:**
  - Confirmed **`qwen3:8b` (`/no_think`)** as the **#1 active production model** (`.env` & `config.py`).
  - Documented the full 4-model ablation (`aya-v3` `63.66` → `qwen-v4.0` `62.68` → `qwen-v4.1` `73.23` → `qwen3:8b` `77.90`) proving data quality (`+10.55` pts) and showing that the highest-ROI path to `85+/100` is **Option B (Dialect-Bridge Adaptive CRAG)** + **Two-Component Retriever/Generator Eval**.
- **Improvement:** `0.0%` hallucination in production and a clear, evidence-backed RAG enhancement roadmap.

### 1.12 Full In-Conversation Memory, Clean IIT/GLID Catalog & "Nouvelle conversation" Session Reset
- **Problem:** On `qwen3:8b`, `INQUIRE_PROGRAMS` / `FEE_AND_SCHOLARSHIP_INFO` turns still cleared `bounded_turns = []` (an old Aya anti-repetition workaround), preventing VISION from remembering earlier turns like `"wel GLid ?"` in the same chat; also `sendMessageStream` didn't persist `session_id`, and the catalog chunk printed raw `[IIT-ING-...]` codes without naming `GLID/ARSI/SDIA`.
- **Root Cause:** Legacy Aya history-clearing rule in `llm_service.py`, missing `setStoredGuestSessionId` in `sendMessageStream`, and raw `prog.code` formatting in `vision_supervisor.py`.
- **Solution:**
  - Kept up to `16` history messages (`8` turns) across all academic turns in `backend/app/services/llm_service.py` (clearing only on pure social turns or explicit user corrections).
  - Persisted `session_id` on both `sendMessage` and `sendMessageStream`, and added `chatService.startNewConversation()` in `frontend/src/services/chat-service.ts`, `page.tsx`, and `ChatContainer.tsx` so session memory resets **only** when clicking *"Nouvelle conversation"*.
  - Cleaned `_load_school_catalog_fallback_chunks` in `vision_supervisor.py` (no raw DB codes, explicit `Institut International de Technologie — Sfax` + `GLID`, `ARSI`, `SDIA`).
- **Improvement:** Seamless multi-turn recall within each conversation, clean session rotation on *"Nouvelle conversation"*, and complete IIT/GLID catalog answers.

### 1.13 Resilient VLM Transcript JSON Extraction (`5_releve.pdf` `502 Malformed JSON` Fix)
- **Problem:** Uploading a dense scanned transcript (`5_releve.pdf`) to `POST /api/v1/documents/extract-and-sync-transcript` with `qwen2.5vl:7b` returned `502 Bad Gateway: Malformed JSON payload received from Vision LLM provider.` without any diagnostic details in backend logs.
- **Root Cause:** `_call_vlm_openai_compatible` in `backend/app/services/vlm_transcript_service.py` capped VLM output at `max_tokens=2048` (truncating multi-UE university transcripts mid-JSON) and ran strict `json.loads(_strip_json_fences(raw_content))` with no prose/fence extraction, trailing-comma cleanup, truncation salvage, or parse-failure logging.
- **Solution:**
  - Raised `max_tokens` to `4096` and added `_parse_vlm_json_payload` + `_salvage_truncated_vlm_json` in `backend/app/services/vlm_transcript_service.py` to strip `<think>`/prose wrappers, clean trailing commas, and salvage completed subjects/fields on truncated outputs (flagging `needs_manual_review = True` + warning).
  - Added structured warning logs (`model`, `finish_reason`, `len`, `head`, `tail`) on any remaining parse failure.
- **Improvement:** Dense scanned university/Bac transcripts (`15–30` modules) extract cleanly without brittle `502` failures while preserving strict HITL manual-review flags when truncated.

### 1.14 Bounded Agent Control Loop, Strict BDR vs. BDV Split & Multi-Agent / JARVIS Justification (M. Taoufik Follow-Up, PR #144)
- **Problem:** Naive `LLM + RAG` ran vector search over all unstructured documents even for structured tuition/catalog queries, and M. Taoufik Ben Abdallah's academic review (`2026-12-15`) requested (1) a rigorous Multi-Agent (`VISION` + sub-agents) vs. Single-Agent defense, (2) replacing plain `LLM + RAG` with a bounded **Agent Control Loop (`LLM + Control Loop + Tools`)**, (3) strict separation between **`BDR`** (PostgreSQL SQL) and **`BDV`** (`pgvector` regulatory docs only), and (4) an audit of **`JARVIS`**.
- **Root Cause:** No iterative control loop existed between `BDR` SQL tools and `BDV` RAG, and non-regulatory catalog/brochure documents were treated identically to institutional regulations.
- **Solution:**
  - Implemented `AgentToolDispatcher.run_bounded_control_loop()` (`AGENT_CONTROL_LOOP_MAX_ITERATIONS <= 2`) in `backend/app/services/agent_tools_service.py` and wired it into `VisionSupervisor._run_subagent_tools()`: Iteration 1 executes **`BDR` PostgreSQL SQL tools** (`get_prix` / `get_program_prerequisites_and_fees_tool`, `get_formation` / `get_program_details_tool`, `evaluate_eligibility_tool`, `list_school_programs_tool`, `compare_programs_tool`) while Iteration 2 executes **`BDV` Vector RAG** (`rag_hybrid_search_tool`) only for regulatory/policy queries (`REGULATORY_RAG_CATEGORIES = ("reglement", "admission_rules", "equivalence_grid", "faq")`) or controlled fallback.
  - Published [`architecture/multi_agent_architecture_justification.md`](../architecture/multi_agent_architecture_justification.md) covering the 5 engineering reasons for Multi-Agent (`RBAC` tool isolation, Give-or-Keep boundary, `<= 4` tool schemas for local 8B `qwen3:8b`, heterogeneous `LLM`/`VLM`/`code`/`rules`, and `core.outbox` async decoupling), `BDR` vs. `BDV` matrix, `JARVIS` audit (`2.1_Scheduler` pure SQL `code`, `2.2_Messenger` template-bounded `LLM`, `2.3_Fixer` rules + summary `LLM`), Mermaid architecture diagram, and defense Q&A.
- **Improvement:** Structured queries resolve deterministically in 1 BDR SQL iteration without vector noise, regulatory RAG is isolated from unstructured brochures, and the full M. Taoufik defense is documented in the repository.

### 1.15 Embedded Local Dual-Model `faster-whisper` STT, Domain Normalizer & Localized Voice UX (PR #170)
- **Problem:** Voice notes required an external Whisper HTTP server (`:8001`), raw STT transcriptions corrupted NAU acronyms (`IIT`/`ISB`/`ISA` → `"ETA"`, `"ESB"`, `"Lisa"`), mixed English/Derja routing missed multi-school comparisons, and `VoiceNoteReviewCard.tsx` displayed hardcoded French strings and internal model names (`large-v3-turbo`).
- **Root Cause:** No in-process CTranslate2 `faster-whisper` runtime existed in the backend container, acoustic/phonetic post-processing did not cover Tunisian Derja/Arabizi academic homophones, and voice UI components lacked i18n keys.
- **Solution:**
  - Embedded local `faster-whisper` (`WHISPER_ENGINE=faster_whisper`, `WHISPER_DEVICE=auto`, `int8`, Silero VAD) in `backend/app/services/whisper_service.py` with dual-model auto-routing (`whisper-small` for FR/EN + Apache 2.0 `TheBiggyBang/whisper-small-tunisian-derja-ct2` when Arabic/Derja is detected) and `normalize_whisper_domain_acronyms()`.
  - Added English and Tunisian/Arabic multi-school cues (`_extract_mentioned_schools`, engineering/fee patterns) in `backend/app/services/agent_tools_service.py`.
  - Localized `frontend/src/components/chat/VoiceNoteReviewCard.tsx` (`FR`/`EN`/`AR` via `i18n.tsx`), hid raw model/language selectors in favor of clean auto-detection, and streamed replies live after voice confirmation (`ChatContainer.tsx`).
- **Improvement:** Keyless self-hosted voice transcription across FR/EN/AR/Derja with accurate NAU acronym preservation and clean multi-language UX.

### 1.16 Full NAU BDR Consolidation (`IIT` + `ISB` + `ISA`), Regulatory BDV Pruning & Default BDR-First Activation (Issue #159 / `Bonus-S3-2` / PR #171)
- **Problem:** `core.program` only held 16 programs with legacy `demo_seed_placeholder` tuition rows (`7500`/`8200`/`8900` DT), `knowledge.chunks` still stored `117` non-regulatory docs (`782` chunks), `AGENT_BDR_FIRST_ROUTING` and `RAG_REGULATORY_ONLY` still defaulted to `False`, and live 4-language HTTP testing caught 3 runtime gaps: `qwen3:8b` inventing `12 000 DT` on unpublished ISB MBA fees, `"licences et masters"` filtering to licences only (`limit=15`, `items[:6]` citation truncation), and Arabic `"الهندسة المعمارية"` missing `ISA-ARCHI-1` alias matching.
- **Root Cause:** Partial ISB/ISA seeding in `seed_db.py`, missing regulatory pruning CLI/metadata sync in `corpus_indexer_service.py`, unflipped production flags in `config.py`/`.env.example`, missing explicit unpublished-fee safeguard in `_format_catalog_structured_snippet()`, and single-level/prefix regex assumptions in `agent_tools_service.py`.
- **Solution:**
  - Consolidated `backend/scripts/seed_db.py` to **36 official active programs** (`9` IIT, `24` ISB, `3` ISA), purged legacy `demo_seed_placeholder` rows in favor of **10 verified official fees** (`7002`/`5499`/`5004`/`6003`/`6984 TND`; `0` placeholders, **0 invented ISB fees**), and seeded **45 verified prerequisites**.
  - Reclassified `ISA-WEB-GUIDE-REGLEMENT-INTERIEUR` → `reglement` and `IIT-WEB-BOURSE` / `IIT-WEB-PROCEDURE-ET-FRAIS-DINSCRIPTION` → `admission_rules` in manifests, and added `--regulatory-only` + `--prune-non-regulatory` + `CorpusDocument` metadata sync to `corpus_indexer_service.py` and `index_corpus.py` (pruning `117` non-regulatory docs / `782` chunks; indexing all **`11` regulatory docs / `29` chunks**).
  - Enabled **`AGENT_BDR_FIRST_ROUTING=True`** and **`RAG_REGULATORY_ONLY=True`** by default (`config.py`, `.env.example`), added explicit unpublished-fee instructions when `fees=[]`, expanded all 24 ISB aliases + Arabic `(?:ال)?هندسة\s+(?:ال)?معمارية` alias, supported multi-level catalog queries (`limit=40` cross-school / `30` single-school + grouped citations), and updated [`architecture/multi_agent_architecture_justification.md`](../architecture/multi_agent_architecture_justification.md) §5.
- **Improvement:** Zero invented ISB tuition amounts across live 4-language HTTP tests (`FR` / `Arabizi` / `AR` / `Derja`), complete 36-program PostgreSQL BDR truth, strictly 11-doc / 29-chunk regulatory BDV, and green GitHub CI (`Backend CI`, `Frontend CI`, `Repo Hygiene & Scripts`).

---

## 2. Planned Next Improvements (Roadmap)

1. **Local Ollama Latency Benchmark (Zero Tunnel Overhead):**
   - Remote Pinggy/Cloudflare tunnels add significant network RTT on top of inference (`~12.5s` avg in remote eval). Running `smartcampus-aya-v3` locally via Ollama (`http://host.docker.internal:11434/v1`) is expected to cut end-to-end latency substantially — benchmark with `ml/scripts/evaluate_v3_metrics.py` once tested locally.
2. **Fine-Tune V4 (RAG-Grounded Fee & Program Q&A + DPO Preference Alignment):**
   - Current V3 Exact Match (`32%`) and Faithfulness (`0.538`) drop when the model overly hedges on fees or mixes track details in Arabic/Arabizi.
   - **V4 Plan:** Add 300–500 RAG-grounded Q&A examples generated directly from the `125` official NAU docs (explicitly training the model to quote exact verified numbers like `776 DT/9 mois` when present in context, and say *"Je ne dispose pas de cette information dans les documents officiels"* when absent) + **DPO (Direct Preference Optimization)** pairs contrasting concise grounded French answers against verbose/hedging answers.
3. **Multilingual Embedding Upgrade in Docker (`bge-m3`):**
   - Align Docker backend's dense retriever (`rag_retrieval_service.py`) with `bge-m3` (1024-dim) for stronger native Arabic/French/English cross-lingual similarity alongside `expand_dialect_query_for_rag`.
4. **Option B — Personalized "Dialect-Bridge Adaptive CRAG" (`SmartCampus-Qwen-V4` / `qwen3:8b` Query Rewriter + Dynamic-Alpha RRF + Self-Correcting Retry):**
   - **Why Option B over `NLLB-200 (aeb_Arab)`:** `NLLB-200` only accepts Arabic script (breaking on mixed Latin Arabizi + French code-switching), adds `~1.2–2.4 GB` weights, and lacks NAU domain awareness. Option B reuses our already-loaded `SmartCampus-Qwen-V4` / `qwen3:8b` (`/no_think`, `max_tokens=64`, zero extra RAM).
   - **3-Part Architecture:**
     1. **Neural Dialect-to-French + School-Intent Rewriter:** Translates unseen Tunisian Arabizi/Derja/Arabic/mixed queries into clean French academic search queries while extracting `school_filter` (`IIT` / `ISB` / `ISA` / `all`) and preserving acronyms (`GLID`, `ARSI`, `SDIA`).
     2. **Dialect-Adaptive Dynamic-Alpha RRF:** Shifts weights dynamically (`0.60` BM25 / `0.40` Dense for French/acronyms; `0.75` Dense `bge-m3` / `0.25` BM25 for Arabizi/Derja/Arabic) + optional `BAAI/bge-reranker-v2-m3` Top-15 → Top-3 reranking.
     3. **1-Step Self-Correcting CRAG Loop:** When `crag_status` is `LOW_CONFIDENCE` or `NO_MATCH`, automatically broadens/reformulates the French search query once and re-queries `pgvector` before answering.
5. **True Reflection / Evaluator Node (Agentic Self-Verification):**
   - Upgrade `output_guardrail` + CRAG into an explicit **Reflection / Evaluator** check that verifies quoted amounts (`778 DT`, `234 €`, `776 DT`) and `[Source N]` citations against retrieved chunks before streaming, triggering a targeted regeneration if a mismatch is detected.
6. **Two-Component & Hybrid RAG Evaluation (*Retriever* + *Generator*):**
   - Separate evaluation into **Retriever metrics** (`Hit@5`, `MRR`, `Context Precision`, `Context Recall`) and **Generator metrics** (`Exactitude / EM`, `Abstention / Hallucination`, `Faithfulness`, `Answer Relevance`).
   - Upgrade to **Hybrid Evaluation**: combine deterministic keyword/EM checks with **`bge-m3` semantic cosine similarity**, self-hosted **`qwen3:8b` LLM-as-a-Judge** scoring, and **human validation** on tricky Arabizi/Derja edge cases.
