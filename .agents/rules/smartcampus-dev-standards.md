# SmartCampus AI — Team Engineering & Pre-PR Standards (always on)

Applies to every contributor and AI agent (Antigravity Gemini/Claude, Claude Code, Cursor,
Codex) working on `SmartCampus_NightAgents`.

---

## 1. Read Real Code & Issue Before Coding (Never Guess Symbols)
- Always start by inspecting the assigned GitHub issue (`gh issue view <N>`) and syncing
  the target integration branch (`dev`) before creating a feature branch.
- **Grep exact identifiers in the live codebase** before referencing them in code, prompts,
  or tests:
  - Active API routers (`backend/app/api/v1/router.py`): `/health`, `/auth`, `/chat`,
    `/rag`, `/voice-notes`, `/catalog`, `/documents`, `/knowledge/documents`.
  - Exact VISION intents (`backend/app/services/llm_service.py`):
    `INQUIRE_PROGRAMS`, `TRACK_RECOMMENDATION`, `CHECK_ELIGIBILITY`,
    `PREINSCRIPTION_AND_RELEVE`, `INTERVIEW_SCHEDULING`, `ADMISSION_GOVERNANCE`,
    `GUEST_SESSION_POLICY`, `DATA_PRIVACY`, `OUT_OF_CORPUS_TRAP`,
    `CLARIFICATION_REQUIRED`, `GENERAL_ORIENTATION`.
    *(Never invent alias names such as `RECOMMEND_PATH`.)*
  - Exact VISION / JARVIS sub-agents: `1.1_Listener`, `1.2_Librarian`, `1.3_Gatekeeper`,
    `1.4_Reader`, `1.5_Advisor`, `1.6_Registrar`, `2.1_Scheduler`, `2.2_Messenger`,
    `2.3_Fixer`.
  - Exact runtime config defaults (`backend/app/core/config.py`):
    `LLM_MODEL="aya-expanse:8b"` (alt `qwen3:8b` with `LLM_ENABLE_THINKING=False`),
    `VLM_MODEL="qwen2.5vl:7b"`, `EMBEDDING_MODEL="bge-m3"` (`1024d`),
    `RERANKER_MODEL="BAAI/bge-reranker-v2-m3"`, `WHISPER_MODEL="whisper-large-v3"`.
- **Keep docs & frontend types in lockstep with runtime output:**
  - Whenever you add or modify an API endpoint, schema field, `provider`, `model_used`, or
    response payload, update `architecture/api_contract.md` and `frontend/src/types/index.ts`
    using **actual runtime values** (never hand-invented strings or mismatched examples).

---

## 2. Corpus Ground Truth & Anti-Hallucination
- **IIT official corpus ground truth:** 42 scraped verbatim official `https://iit.tn/` pages
  and `manifest.json` live in `backend/data/corpus/iit/`. Verify every IIT fee, program,
  accreditation, scholarship rule, and prerequisite directly against those Markdown files.
- **Never copy `backend/scripts/seed_db.py` demo placeholders as real institutional fees**
  in datasets, tests, docs, or prompts.
- **ISB & ISA unscraped facts:** official ISB/ISA web documents are not yet ingested into
  `knowledge.chunks`; keep unverified ISB/ISA facts explicitly marked `TODO(corpus): ...`
  and never fabricate figures or deadlines.
- **Evaluation datasets (`backend/tests/data/rag_evaluation_dataset.json`):**
  - `is_out_of_corpus_trap: true` is strictly for topics absent from NAU's catalog (e.g.
    medicine, law, aviation, unindexed dorm prices).
  - Questions whose false premise is explicitly answered/refuted by the official corpus
    (e.g. refund rules, 100% automatic scholarship myth, AI admission decision myth) must
    have `is_out_of_corpus_trap: false` and `is_adversarial_premise: true`.

---

## 3. Async SQLAlchemy, PostgreSQL 16, State Machines & RBAC
- **Prevent `MissingGreenlet` crashes after `commit()` / `rollback()`:**
  - Capture all needed scalar fields (`job.id`, `doc.id`, `doc.code`, `version.version_number`)
    into local Python variables **before** `await db.commit()` or `await db.rollback()`.
  - Never access lazy-loaded ORM attributes on an expired instance after rollback/commit
    (mocks hide this bug; real PostgreSQL 16 + `asyncpg` crashes immediately).
- **Enforce school-scope RBAC everywhere:**
  - Every `responsable` endpoint, service helper, and background job processor must filter
    and authorize by `actor.school_scope` (`iit | isb | isa`) and never leak or process
    another school's documents, dossiers, or jobs.
- **Test state-machine edge cases explicitly:**
  - Verify rejected transitions (`409 Conflict` on `ARCHIVED` reindex, `CANCELLED` job must
    not be resurrected, `force_reindex=True` must not sweep `DEACTIVATE` jobs, atomic
    active-version swap, `SELECT ... FOR UPDATE` for appointment slot locking).
- **Human-in-the-Loop (HITL) lock:**
  - `FORBIDDEN_AGENT_STATUSES` (`ADMITTED`, `WAITLIST`, `REJECTED`) must never be set,
    proposed as final, or promised by any agent, tool, or fallback template.

---

## 4. Multilingual (4 Registers) & RAG Guardrails
- **All 4 registers are first-class:** French (`fr`), Modern Standard Arabic / Fusha (`ar`),
  Tunisian Derja in Arabic script (`ar-TN`), and Arabizi (`ar-TN-arabizi`).
  - Never reply in Fusha to a Derja or Arabizi message.
- **Cross-lingual RAG caution:** the official corpus in `knowledge.chunks` is currently in
  French. Never add lexical coverage heuristics that divide matched terms by raw query token
  count in a way that falsely refuses valid Arabic/Derja queries when substantive domain
  terms matched.
- **Respect sub-agent responsibilities on `NO_MATCH`:**
  - `1.2_Librarian` and concrete numerical/regulatory queries (fees, grade thresholds,
    deadlines, scholarships, prerequisites/passerelles) must refuse deterministically on
    `NO_MATCH` without calling the LLM.
  - Do **not** hijack advisory sub-agents (`1.5_Advisor`, `1.1_Listener`) on general
    orientation questions (e.g. `campus_scope="ISB"` where `knowledge.chunks` has no ISB docs
    yet); preserve the `SA-62` empty-context anti-hallucination prompt instruction instead.
- **Prompt context budget (`SA-62`):** keep formatted RAG context strictly `<= max_tokens`
  (default `1500`), preserve contiguous `[Source 1]..[Source N]` indexing even when blank
  chunks are skipped, and keep the empty-context anti-hallucination guardrail active.

---

## 5. Mandatory Pre-PR Verification & Proof (Never Mocks Alone)
Before pushing or opening a pull request targeting `dev`:

1. **Backend lint & full test suite** (with external API keys cleared, matching CI):
   ```bash
   cd backend && ruff check . && pytest -q -W ignore::DeprecationWarning
   ```
   *(Or via Docker: `docker exec smartcampus_backend sh -c "ruff check . && pytest -q -W ignore::DeprecationWarning"`.)*
2. **Frontend lint & TypeScript check** (whenever touching `frontend/`):
   ```bash
   cd frontend && npm run lint && npx tsc --noEmit
   ```
3. **Live Docker E2E verification (required whenever touching DB, RAG, Redis, auth, VLM, STT, or HTTP endpoints):**
   - Run a live smoke test against `smartcampus_postgres` / `smartcampus_redis` (not just
     `MagicMock` unit tests).
   - For RAG / chat / NLU changes, verify **all 4 registers** (`fr`, `ar`, `ar-TN`,
     `ar-TN-arabizi`), out-of-corpus traps, `NO_MATCH`, and non-Librarian flows (`1.5_Advisor`).
   - Clean up any temporary DB records created during your live smoke test so local Postgres
     stays clean.
4. **PR hygiene & execution proof:**
   - Include `Closes #<issue_number>` and paste **real local execution proof** (test counts,
     `ruff` result, live HTTP/DB smoke output, or UI screenshot if visual) in the PR body.
   - Never commit `.env`, API keys, raw private datasets, `Docs/`, or personal agent files
     (`.agents/rules/*.local.md`, `.agents/rules/mehdi-*`).
