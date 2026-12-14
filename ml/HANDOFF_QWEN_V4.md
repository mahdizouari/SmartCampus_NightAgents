# SmartCampus AI — Seamless Handoff (`SmartCampus-Qwen-V4`)

> **For the next Antigravity agent session:** Read this file + [`ml/IMPROVEMENTS_LOG.md`](./IMPROVEMENTS_LOG.md) first, then continue directly from **Next Steps** below.

---

## 1. Current State & Branch
- **Git Branch:** `feat/v3-aya-finetune-pipeline` (branched from `dev`). Do **not** commit or push without Mahdi's explicit confirmation.
- **Active Base Model (`.env` & `config.py`):** `qwen3:8b` (Apache 2.0, `/no_think` + `reasoning_effort="none"` auto-enabled in `backend/app/services/llm_service.py` for `qwen3`, `smartcampus-qwen`, and `smartcampus-vision`).
- **Google Drive Convention:**
  - Historical Aya V1–V3 stay untouched in `My Drive/SmartCampus_Draft_Aya` and `ml/colab/04_aya_expanse_v3_qlora_gguf.ipynb`.
  - All new V4 artifacts use **`My Drive/SmartCampus-Qwen-V4`** (`data/`, `adapters/`, `eval/`, `gguf/`).

---

## 2. Why We Switched from `aya-expanse` to `Qwen3-8B`
30-case + 2-turn correction live benchmark ([`ml/eval/model_comparison_3way.md`](./eval/model_comparison_3way.md)):

| Model | Composite (/100) | Hallucination Rate | Exact Match | Faithfulness | FR-Only | Follow-Up (`?`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `smartcampus-aya-v3` *(fine-tuned)* | 63.66 | 6.67% | 46.67% | 0.6578 | 86.67% | 3.33% |
| `ministral-3:8b` *(zero-shot)* | 67.02 | 6.67% | 43.33% | 0.6743 | 86.67% | 66.67% |
| `smartcampus-qwen-v4.0` *(830 legacy rows)* | 62.68 | 6.67% | 40.00% | 0.6824 | 96.67% | 3.33% |
| `smartcampus-qwen-v4.1` *(123 RAG + 64 DPO)* | 73.23 | 6.67% | 53.33% | 0.7563 | 96.67% | 73.33% |
| **`qwen3:8b` *(base + our RAG/prompts, #1)*** | **77.90** | **0.0%** | **60.00%** | **0.8160** | **96.67%** | **80.00%** |

---

## 3. What Is Already Implemented & Verified
1. **Part A & Screenshot Fixes:**
   - Arabizi `moyenne mte3i 12` fixed in `backend/app/services/orientation_journey_service.py`.
   - Removed robotic template hijacks (`sa74-orientation-journey-v1`, `clarification-fallback`) when `LLM_FORCE_FRENCH_OUTPUT=True` + live LLM active (`backend/app/services/vision_supervisor.py`).
   - Eliminated `"Mola7dha"` Arabizi disclaimer leakage (`backend/app/services/rag_qa_service.py`).
   - Added whole-sentence Arabizi translation + `[INTERPRÉTATION MOT-À-MOT]` (`arabizi_normalizer.py`, `llm_service.py`).
   - Added proactive full PostgreSQL program catalog injection (`_is_program_catalog_listing_query`, `_infer_catalog_school_scope`) + school-boundary premise correction + user-correction detection (`_USER_CORRECTION_RE`) + anti-repetition history cleanup + proactive French follow-up question rule + `LLM_MAX_TOKENS=768`, `LLM_TOP_P=0.45`, `LLM_FREQUENCY_PENALTY=0.35`.
2. **Part B — Word-by-Word SSE Streaming:**
   - `POST /api/v1/chat/stream` (`backend/app/api/v1/endpoints/chat.py`, `llm_service.py`, `vision_supervisor.py`) + incremental token rendering in `frontend/src/services/chat-service.ts` and `frontend/src/components/chat/ChatContainer.tsx`.
3. **V4.1 Training Artifacts Ready (Pure RAG-Grounded SFT + 60-Pair DPO):**
   - [`ml/scripts/build_v4_dataset.py`](./scripts/build_v4_dataset.py) → generated **V4.1** `ml/data/smartcampus_v4_sft.jsonl` (`123` pure RAG-grounded rows, 0 legacy V3 rows, `100%` follow-up `?`), `ml/data/smartcampus_v4_val.jsonl` (`22` rows), `ml/data/smartcampus_v4_dpo.jsonl` (`60` Phase 3 DPO pairs).
   - [`ml/colab/Modelfile.SmartCampus-Qwen-V4`](./colab/Modelfile.SmartCampus-Qwen-V4)
   - [`ml/colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb`](./colab/05_SmartCampus_Qwen_V4_qlora_dpo_gguf.ipynb) (`lr=5e-5` SFT + 60-pair DPO + fixed Cell 6 system prompt + GGUF + Cell 7 launcher).

---

## 4. Exact Next Steps (Continue Here)
1. **Keep `qwen3:8b` (`/no_think`) as Active Production Model (`77.90/100`, `0.0%` Hallucination):**
   - Already configured in `.env` and `backend/app/core/config.py`. Keep only `qwen3:8b` + `bge-m3` (+ `qwen2.5vl:7b` when needed) loaded in Ollama to avoid VRAM CPU offloading (`~3–7s` latency).
2. **Implement Option B — Personalized "Dialect-Bridge Adaptive CRAG" + Reflection Loop:**
   - Add `qwen3:8b` (`/no_think`, `max_tokens=64`) Dialect-to-French + `school_filter` Query Rewriter, Metadata Pre-Filtering (`school` + `topic`) with CRAG auto-widen (`< 0.55`), Dialect-Adaptive Dynamic-Alpha RRF (`0.75` Dense / `0.25` BM25 for dialect queries), and 1-step Reflection/Self-Correcting retry.
3. **Add Two-Component & Hybrid RAG Evaluation (`Hit@5`, `MRR`, `Context Precision`, `Context Recall`):**
   - Extend `ml/scripts/evaluate_v3_metrics.py` with dedicated Retriever metrics + `bge-m3` semantic similarity + self-hosted `qwen3:8b` LLM-as-a-Judge.
4. **Local Ollama Latency Test & Final PR:**
   - Test locally on Ollama (`http://host.docker.internal:11434/v1`), run full Docker stack verification, then ask Mahdi for confirmation before committing/opening the PR.
