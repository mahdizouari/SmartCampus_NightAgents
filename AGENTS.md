# SmartCampus AI — Agent Rules (always on)

Project: **SmartCampus AI** — agentic, multilingual (French, Modern Standard Arabic,
Tunisian Derja, Arabizi), multimodal (text / voice) orientation & admission platform for
**IIT** and **ISB** (+ **ISA** extension), Groupe 3 "Night Agents", Projet N°3 IA Générative,
NAU 2026-2027.

## Mandatory before ANY task in this repo
1. Read `.agents/skills/smartcampus-project/SKILL.md` **completely** and open the relevant
   files in `.agents/skills/smartcampus-project/references/` and `architecture/`.
2. Follow `.agents/rules/smartcampus-dev-standards.md` for all coding, schema, RAG, testing,
   and PR verification standards.
3. Read the real GitHub issue (`gh issue view <N>`) and inspect the **current** codebase
   (`git status`, `grep`/file reads) — never guess existing intents, routes, models, or enums.

## Hard rules
- **Do not hallucinate.** Never invent program facts (fees, deadlines, thresholds,
  prerequisites, program names/contents), metrics/results, team role assignments, or stack
  choices. Verify official IIT facts verbatim against `backend/data/corpus/iit/*.md`; never
  treat demo placeholders in `backend/scripts/seed_db.py` as real institutional fees. Mark
  unverified ISB/ISA or missing facts as `TODO(corpus): ...` or ask.
- **Source of truth order:** explicit user instruction → GitHub issue acceptance criteria →
  `Docs/Projet_IAG_p3_26_27.pdf` (or `.agents/skills/smartcampus-project/references/source_text/01_official_spec_Projet_N3.txt`)
  → `Docs/SC V3.pdf` / `architecture_v4.md` (and `references/source_text/`) → committed
  `architecture/*.md` contracts (`api_contract.md`, `rbac_matrix.md`, `agent_orchestration.md`)
  → `backend/data/corpus/iit/*.md`. v3/v4 supersede v2.
- **Humans decide admissions (HITL).** No agent, prompt, or tool may admit, waitlist, or
  reject a candidate (`ADMITTED`, `WAITLIST`, `REJECTED` are exclusive to the human
  `NAU Responsable`).
- **Keep exact names** from the architecture and codebase: orchestrators (`VISION`, `JARVIS`,
  optional `ATLAS`), sub-agents (`1.1_Listener`–`1.6_Registrar`, `2.1_Scheduler`–`2.3_Fixer`),
  candidate statuses, appointment states, intents, and DB schemas (`core`, `iit`, `isb`,
  `isa`, `knowledge`).
- **Give-or-Keep auth & RBAC:** chatting/orientation works anonymously (`VISITOR`); auth is
  required before transcript upload, shortlist saving, pre-inscription, or booking. Every
  `responsable` action must enforce `actor.school_scope` isolation.
- **Never trust mocks alone:** verify DB, RAG, Redis, auth, and HTTP changes live against
  Docker PostgreSQL 16 / Redis across all 4 language registers before opening a PR.
- If a request contradicts a recorded decision or touches an open item in
  `.agents/skills/smartcampus-project/references/open_questions.md`, **stop and ask**.
- Never modify files in `Docs/` unless explicitly asked. Never commit `.env`, raw private
  datasets, or personal `.agents/rules/*.local.md` / `mehdi-*` files.
