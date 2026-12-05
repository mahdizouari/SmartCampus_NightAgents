# Open Questions, Unknowns & Doc Inconsistencies

**Rule:** never silently resolve anything here. Ask the user, or use a clearly marked
placeholder (`TODO(open-question): ...`). When the user answers, update this file (move
the item to "Resolved" with the date and answer).

## Unknown — not in any document
| # | Topic | Notes |
| :-- | :-- | :-- |
| U1 | Official program corpus for ISB & ISA | **IIT partially resolved (2026-11-29):** 42 official `https://iit.tn/` pages scraped verbatim into `backend/data/corpus/iit/`. Official **ISB** and **ISA** corpus documents are still pending; keep unverified ISB/ISA facts marked `TODO(corpus): ...`. |
| U2 | Eligibility rules (Bac / Licence / Prépa) | v3 says YAML rules maintained by Admin; official NAU numeric thresholds still require confirmation (demo thresholds in `seed_db.py` are placeholders only). |
| U3 | ISB / ISA fees, deadlines & campaign dates | IIT fees published on `iit.tn` are captured in `backend/data/corpus/iit/*.md`; official ISB/ISA fee grids and campaign deadlines remain pending and must be served from DB/corpus tables, never invented. |
| U4 | `score_compatibilite()` weights & features | Only constraint: academic + stated-interest features only (bias). |
| U6 | Hosted fallback provider | Groq API used in Sprint 1 prototype; retained only as optional emergency fallback. |
| U10 | Message templates (emails/SMS) and languages used per channel | RH-approved; content unknown. |
| U11 | Deployment target (local Docker, cloud, GPU availability) | Local Docker Compose active for dev/demo; final production/GPU hosting TBD. |
| U12 | Retention durations | v3 table is a *proposal* to validate with NAU administration. |

## Scope to confirm
| # | Topic | Notes |
| :-- | :-- | :-- |
| S2 | Actor model for the diagram | v3 merges Resp. académique + Resp. entretien into "NAU Responsable"; may need specialisation if the jury wants the spec's 6 actors. |
| S3 | ATLAS & TTS | Optional / stretch only. |

## Inconsistencies spotted in the docs
| # | Where | Issue |
| :-- | :-- | :-- |
| I1 | SC V3 §3 stack table | Says "reduces ops for a **7-person** team" — team is **5** members everywhere else. Treat as typo. |
| I2 | SC V3 §1 vs §12 | §1 says "3 primary + **3** secondary" actors; §12 and §2 table give 3 primary + **2** secondary (Direction, Admin) + system actors. Use §2 table. |
| I3 | Project name | Spec title = "SmartCampus AI"; spec §1 body says "CampusGuide AI". Use **SmartCampus AI**. |
| I4 | Step 2 owner | Pipeline table lists step 2 owner as VISION 1.2 (Librarian, RAG) while profile building is described under 1.3 Gatekeeper. Step 2 = Q&A + profile learning; both sub-agents involved. |
| I5 | Spec "Whisper (STT / TTS)" | Whisper is STT only; TTS needs another model (optional). |
| I6 | Appointment state machine | Only available as a graphical diagram (SC V3 p. 7); the textual transitions in data_model.md are an interpretation. |

## Resolved
- **U5 (2026-11-25, updated 2026-12-03 — Professor evaluation alignment & empirical benchmark):** Pivoted primary models to 100% free, open-weight, downloadable $\le$ 9B models for local **Ollama** + **Google Colab Pro** QLoRA fine-tuning:
  - **LLM (Text, RAG, Agents):** `aya-expanse:8b` configured as primary VISION model (`backend/app/core/config.py`), with `Qwen/Qwen3-8B` (`qwen3:8b`, Apache 2.0, `LLM_ENABLE_THINKING=False`) as alternative; fine-tuned via 4-bit **QLoRA** (`Unsloth` / `PEFT`).
  - **VLM (`1.4_Reader` OCR):** `qwen2.5vl:7b` (`Qwen/Qwen2.5-VL-7B-Instruct`, Apache 2.0).
  - **RAG Embeddings & Reranker (`pgvector`):** `BAAI/bge-m3` (`1024d`, MIT) + `BAAI/bge-reranker-v2-m3` hook. Implemented as **Multilingual Hybrid + Corrective RAG** (`pgvector` HNSW cosine + PostgreSQL `TSVECTOR` GIN + weighted RRF + CRAG relevance gate).
  - **STT:** `whisper-large-v3`.
- **U7 (2026-12-03 — Repository layout):** Monorepo with `backend/` (Python 3.12, FastAPI, SQLAlchemy async + `asyncpg`, Alembic, `uv`, Ruff, Pytest), `frontend/` (Node.js 20, Next.js / React / TypeScript), `architecture/` design contracts, and `docker-compose.yml` (PostgreSQL 16 + `pgvector`, Redis, FastAPI, Next.js).
- **U8 (2026-12-03 — Team roster & task ownership):** Groupe 3 "Night Agents" — Mehdi Zouari (Team Lead), Moataz Triki, Yassine Guermazi, Melek Rekik, Youssef Trabelsi. Concrete sprint task assignments are tracked live on GitHub Issues (`gh issue list`).
- **S1 (2026-12-05 — ISA orientation target):** Melek confirmed that `target_schools` in SA-78 may include IIT, ISB, and ISA. This resolves the target-school scope for the candidate orientation dossier; it does not assert that ISA's official program corpus is available.
- **U9 (2026-12-05 — SA-86 QCM bank content and storage):** Melek approved an original French draft based on generic reasoning and discipline knowledge, not institution-specific admission requirements; it must remain marked as requiring NAU approval before production use. The validated JSON bank is the source of truth and the loader/query/sampling service reads it directly. No database question-bank schema is introduced because one is not specified; the existing school `qcm_results` tables continue to store candidate results.
