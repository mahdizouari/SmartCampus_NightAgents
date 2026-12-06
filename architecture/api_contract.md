# SmartCampus AI — Contrat d'Interface & Spécification REST OpenAPI (`SA-5.2`)

> **Tâche :** `[SA-5]` Concevoir les API et les règles d'accès — Contrat d'API REST & Schémas (aligné Sprint 1 + Sprint 2)  
> **Référence associée :** [rbac_matrix.md](./rbac_matrix.md) (`SA-5.1`)  
> **Routeurs FastAPI actifs :** `backend/app/api/v1/router.py` (`/auth`, `/chat`, `/rag`, `/voice-notes`, `/catalog`, `/documents`, `/knowledge/documents`, `/health`)  
> **Standard :** OpenAPI Specification v3.1 / RFC 7807 (Problem Details)

---

## 1. Conventions Générales & Format des Échanges

### 1.1 Base URLs, Préfixes & Variables d'Environnement

L'ensemble des URLs de l'API est piloté par variables d'environnement (`.env`) côté backend et frontend :

* **Développement Local (Docker Compose / Uvicorn) :**
  * Backend API : `http://localhost:8000/api/v1` (`API_V1_STR=/api/v1`)
  * Frontend Next.js : `http://localhost:3000` (consomme `NEXT_PUBLIC_API_URL=http://localhost:8000/api/v1`)
  * Sondes techniques de vie : `GET /health`, `GET /health/db`, `GET /health/redis` (également exposées sous `/api/v1/health*`)
  * Documentation interactive : `http://localhost:8000/docs` (Swagger UI) et `/redoc`
* **Déploiement Cible :** `https://${API_DOMAIN}/api/v1` (aucune URL n'est figée en dur dans le code applicatif).

### 1.2 Découpage des Préfixes par Domaine Métier (`/api/v1/*`)

**Modules actifs implémentés dans `backend/app/api/v1/router.py` :**
* `/api/v1/auth` : Sessions invités signées (`VISITOR`, TTL 7j), OTP email/SMS, Google OAuth 2.0, **fusion automatique Redis -> PostgreSQL (`VISITOR -> CANDIDATE`)**, rafraîchissement JWT et consentement INPDP (Loi 2004-63).
* `/api/v1/chat` : Dialogue multilingue (FR, Fusha, Derja, Arabizi) orchestré par le superviseur LangGraph `VISION` (`aya-expanse:8b` / `smartcampus-aya-v2` ou alternative Apache 2.0 `qwen3:8b` `/no_think` sur Ollama local), enrichi par la recherche hybride automatique et le statut Corrective RAG (`SA-63`).
* `/api/v1/rag` : Questions-réponses RAG dédiées (`1.2_Librarian`, `SA-63`) avec citations structurées (`[Source N]`), statut Corrective RAG (`GROUNDED | LOW_CONFIDENCE | NO_MATCH`) et refus déterministe zéro hallucination hors corpus officiel.
* `/api/v1/voice-notes` : Transcription vocale locale sans clé (`WHISPER_PROVIDER=local`, `whisper-large-v3`) avec relecture obligatoire avant exécution par `VISION`.
* `/api/v1/catalog` : Consultation publique (`GET`) et gestion CRUD cloisonnée par école pour le `Responsable` (`POST / PATCH / DELETE` via `require_catalog_manager` ; registre racine `/schools` via `require_catalog_admin`).
* `/api/v1/documents` : Extraction VLM locale sans clé (`qwen2.5vl:7b` sur Ollama) des relevés tunisiens (Bac & Licence) et synchronisation au profil PostgreSQL (`Bonus-1` & `Bonus-2`).
* `/api/v1/knowledge/documents` : Gestion du corpus officiel RAG (`SA-49` / `SA-50` / `SA-56`), détection de changements `SHA-256`, versioning immuable, promotion/rollback et suivi des jobs `bge-m3` (`vector(1024)`), alimenté notamment par les 42 documents officiels `https://iit.tn/` (`backend/data/corpus/iit/` + `backend/scripts/sync_iit_corpus.py`).
* `/api/v1/appointments` : Gestion déterministe des créneaux `core.slot` (`FREE -> HELD -> BOOKED`, `SELECT ... FOR UPDATE`) et des rendez-vous d'entretien `core.appointment` (`JARVIS 2.1_Scheduler` — `SA-83`), reports plafonnés à 2 avec escalade automatique `422 RESCHEDULE_LIMIT_EXCEEDED` vers `core.rh_ticket`, et libération de créneau sur annulation.
* `/api/v1/preinscriptions` : Préremplissage à partir du relevé confirmé et évaluation SA-79 (`GET /prefill`), dépôt authentifié et suivi (`1.6_Registrar`, SA-82), avec consentement INPDP, routage vers le schéma de l'école et événement outbox pour JARVIS.
* `/api/v1/qcm` : Sessions QCM adaptatives interactives de 5 à 10 questions (`1.6_Registrar`, `SA-87`) tirées de la banque validée (`SA-86`) sans jamais exposer la clé de réponse côté client, et évaluation déterministe avec bilan diagnostique HITL pour le Responsable NAU (`SA-88` : `POST /qcm/evaluate`, `GET /qcm/results/{id}/report`, `GET /qcm/candidates/{id}/report`), persistance `<school>.qcm_results`, passage à `QCM_DONE` et événement outbox `"qcm_completed"`.

**Modules cibles complémentaires (Sprint 2 / Sprint 3) :**
* `/api/v1/orientation` : Règles d'éligibilité (`1.3_Gatekeeper`) et `score_compatibilite()` (`1.5_Advisor`).
* `/api/v1/enrolment` : QCM ciblé (`1.6_Registrar`).
* `/api/v1/rh` : File d'escalade `Human RH` (`owner in {JARVIS, RH:<user>}`).
* `/api/v1/responsable` : Disponibilités d'entretiens, suivi des dossiers/briefs 1 page et **décision finale HITL signée (`ADMITTED | WAITLIST | REJECTED`)**.

### 1.3 En-têtes Standards & Authentification Progressive
* `Content-Type: application/json` (ou `multipart/form-data` pour l'envoi de fichiers audio/PDF/images/corpus)
* `Cookie: smartcampus_guest_session=<signed_token>` ou `X-Session-ID: <UUIDv4>` : Identifie un **`VISITOR`** sans compte (`guest` / `visitor` / `visiteur`).
* `Authorization: Bearer <JWT>` : Identifie un **`CANDIDATE`** (`role` dans `candidate`, `candidat`, `student`), un **`RESPONSABLE`** (`role: responsable` + `school_scope: iit | isb | isa`), ou un agent support `HUMAN_RH` (`role: rh`). Tout appelant authentifié est lié strictement à son identité JWT (anti-IDOR).
* `X-Request-ID: <UUIDv4>` : Identifiant de corrélation distribuée.

### 1.4 Format Uniforme des Erreurs API

```json
{
  "error_code": "VALIDATION_ERROR",
  "status": 422,
  "message": "Unprocessable Entity",
  "detail": "Field 'declared_average' must be between 0 and 20.",
  "instance": "/api/v1/orientation/check-eligibility",
  "invalid_params": [
    {
      "name": "declared_average",
      "reason": "ensure this value is less than or equal to 20"
    }
  ]
}
```

---

## 2. Définitions TypeScript Clés (`frontend/src/types/index.ts` & Contrats Partagés)

```typescript
// --- Stade Canonique de l'Acteur ---
export type ActorStage = 'VISITOR' | 'CANDIDATE' | 'RESPONSABLE';

// --- États du Candidat (16 valeurs PostgreSQL exactes) ---
export type CandidateStatus =
  | 'ANONYMOUS'
  | 'PROFILING'
  | 'ELIGIBLE'
  | 'INELIGIBLE'
  | 'ORIENTED'
  | 'AUTHENTICATED'
  | 'PREINSCRIBED'
  | 'QCM_DONE'
  | 'SCHEDULED'
  | 'INTERVIEWED'
  | 'ADMITTED'
  | 'WAITLIST'
  | 'REJECTED'
  | 'DORMANT'
  | 'ESCALATED'
  | 'WITHDRAWN';

// --- États des Créneaux & Rendez-vous ---
export type SlotStatus = 'FREE' | 'HELD' | 'BOOKED';

export type AppointmentStatus =
  | 'AWAITING_SLOT'
  | 'INVITED'
  | 'BOOKED'
  | 'REMINDED'
  | 'ATTENDED'
  | 'CANCELLED'
  | 'NO_SHOW'
  | 'ESCALATED'
  | 'WITHDRAWN';

// --- Établissements NAU ---
export type SchoolCode = 'iit' | 'isb' | 'isa';

// --- Décision HITL Exclusive du Responsable ---
export type AdmissionDecision = 'ADMITTED' | 'WAITLIST' | 'REJECTED';

// --- Verdict Corrective RAG & Citations Officielles (SA-63) ---
export type CragStatus = 'GROUNDED' | 'LOW_CONFIDENCE' | 'NO_MATCH';

export interface Citation {
  id: string;
  documentTitle: string;
  source_document?: string;
  documentId?: string;
  schoolCode?: string;
  pageNumber?: number;
  section?: string;
  sectionRef?: string;
  url?: string;
  snippet?: string;
  relevanceScore?: number;
}

export type SourceCitation = Citation;
```

---

## 3. Endpoints REST Détaillés par Module

### Module 1 : Authentification, Sessions `Visitor` & Fusion Automatique (`/auth`)

#### 1.1 `POST /auth/guest-session` *(ainsi que `GET`, `PATCH`, `DELETE /auth/guest-session`)*
* **Objectif :** Émettre ou rafraîchir une session anonyme Redis (TTL glissant 7 jours, cookie signé `smartcampus_guest_session`) pour un `Visiteur` (lycéen, diplômé ou parent/proche).
* **Response `201 Created` (`GuestSessionIssuedResponse`) :**
```json
{
  "session_id": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "status": "ANONYMOUS",
  "actor_stage": "VISITOR",
  "expires_at": "2026-12-04T18:00:00Z",
  "ttl_seconds": 604800,
  "preferred_language": "FR",
  "step": "ANONYMOUS",
  "school_target": null,
  "turn_count": 0,
  "signed_cookie_issued": true,
  "session_data": {}
}
```

#### 1.2 `POST /auth/otp/send`
* **Objectif :** Envoyer un code OTP à 6 chiffres par email ou SMS (`destination` ou alias `email`).
* **Request Schema :**
```json
{
  "channel": "email",
  "destination": "candidat@example.tn"
}
```
* **Response `200 OK` (`OtpSendResponse`) :**
```json
{
  "success": true,
  "message": "OTP sent successfully",
  "expires_in_seconds": 300,
  "retry_after_seconds": 60,
  "dev_otp_code": null
}
```

#### 1.3 `POST /auth/otp/verify` *(et `POST /auth/oauth/google`, `POST /auth/refresh`, `GET /auth/me`)*
* **Objectif :** Valider le code OTP, **fusionner automatiquement** la session `Visitor` éventuelle (depuis `anonymous_session_id`, le cookie `smartcampus_guest_session` ou `X-Session-ID`), effacer le cookie invité et émettre les jetons JWT promouvant l'utilisateur au stade `CANDIDATE` (ou `RESPONSABLE` pour un compte personnel NAU).
* **Request Schema (`OtpVerifyRequest`) :**
```json
{
  "channel": "email",
  "destination": "candidat@example.tn",
  "code": "592814",
  "full_name": "Amine Trabelsi",
  "anonymous_session_id": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "consent_merge": true
}
```
* **Response `200 OK` (`AuthTokenResponse`) :**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "Bearer",
  "expires_in": 3600,
  "actor_stage": "CANDIDATE",
  "session_merged": true,
  "turns_merged": 6,
  "user": {
    "id": "c1a2d3e4-5678-90ab-cdef-1234567890ab",
    "email": "candidat@example.tn",
    "full_name": "Amine Trabelsi",
    "fullName": "Amine Trabelsi",
    "role": "candidate",
    "actor_stage": "CANDIDATE",
    "school_scope": null,
    "school": null,
    "candidate_id": "9f8e7d6c-5432-10ab-cdef-1234567890ab",
    "status": "AUTHENTICATED",
    "isAnonymous": false
  }
}
```

#### 1.4 `POST /auth/merge-session`
* **Objectif :** Endpoint explicite idempotent de fusion d'une session `Visitor` Redis vers le compte `Candidate` PostgreSQL (`core.candidate`, `core.candidate_profile`, `core.guest_sessions`).
* **Response `200 OK` (`SessionMergeResponse`) :**
```json
{
  "candidate_id": "9f8e7d6c-5432-10ab-cdef-1234567890ab",
  "account_id": "c1a2d3e4-5678-90ab-cdef-1234567890ab",
  "anonymous_session_id": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "actor_stage": "CANDIDATE",
  "turns_merged": 6,
  "declared_profile_synced": true,
  "current_status": "AUTHENTICATED",
  "merged_at": "2026-11-28T10:05:00Z",
  "message": "Conversation et profil invité associés avec succès au compte candidat."
}
```

#### 1.5 `POST /auth/consent`
* **Objectif :** Enregistrer le consentement explicite **Loi n° 2004-63 / INPDP** (`ORIENTATION_PROFILE`, `DOCUMENT_OCR`, `ADMISSION_FOLLOWUP`).
* **Request Schema (`ConsentCreateRequest`) :**
```json
{
  "terms_accepted": true,
  "privacy_policy_accepted": true,
  "transcript_processing_accepted": true,
  "policy_version": "2026.1"
}
```
* **Response `200 OK` (`ConsentResponse`) :**
```json
{
  "consent_id": "b0f7e8a1-4321-4def-89ab-9876543210ab",
  "logged_at": "2026-11-28T10:06:00Z",
  "status": "VALID",
  "purposes_granted": ["ORIENTATION_PROFILE", "DOCUMENT_OCR", "ADMISSION_FOLLOWUP"]
}
```

---

### Module 2 : Dialogue Multilingue `VISION` & Notes Vocales (`/chat`, `/voice-notes`)

#### 2.1 `POST /chat/message` *(et `GET /chat/health`, `GET /chat/evaluate-dialect`)*
* **Objectif :** Envoyer un tour texte au superviseur LangGraph `VISION` (`aya-expanse:8b` ou alternative `qwen3:8b` `/no_think` sur Ollama local). Ouvert aux `VISITOR` (cookie/`X-Session-ID`) comme aux `CANDIDATE` (`Bearer JWT`).
* **Request Schema (`ChatMessageRequest`) :**
```json
{
  "message": "chnoma les filières d'ingénieur fel IIT ?",
  "language_hint": "auto",
  "campus_scope": "IIT"
}
```
* **Response `200 OK` (`ChatMessageResponse`) :**
```json
{
  "session_id": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "sessionId": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "reply_text": "Fi l'IIT fama plusieurs spécialités d'ingénieur habilitées [Source 1]...",
  "reply": "Fi l'IIT fama plusieurs spécialités d'ingénieur habilitées [Source 1]...",
  "sub_agent": "1.2_Librarian",
  "subAgent": "1.2_Librarian",
  "detected_language": "ar-TN-arabizi",
  "detectedDialect": "Arabizi",
  "intent": "INQUIRE_PROGRAMS",
  "citations": [
    {
      "id": "iit-formation-01",
      "documentTitle": "Formations IIT — Cycle Ingénieur",
      "source_document": "https://iit.tn/formation/",
      "document_id": "4c92a7b1-2c10-49f1-8d3a-7f12e019ab34",
      "school": "IIT",
      "school_code": "iit",
      "program": "Cycle Ingénieur",
      "page": 1,
      "page_number": 1,
      "section": "Spécialités d'ingénierie",
      "section_ref": "Spécialités d'ingénierie",
      "snippet": "Cycle ingénieur couvrant le génie informatique, le génie industriel, le génie civil et le génie mécanique.",
      "chunk_id": "chunk-iit-formation-01",
      "relevance_score": 0.8742
    }
  ],
  "tool_calls": [
    {
      "tool_name": "rag_hybrid_search_tool",
      "sub_agent": "1.2_Librarian",
      "permission_level": "PUBLIC_READ",
      "arguments": {"query": "chnouma les specialites ingenieur fel IIT", "campus_scope": "IIT", "top_k": 5},
      "status": "EXECUTED",
      "result_summary": "{\"crag_status\": \"GROUNDED\", \"has_grounding\": true, ...}",
      "source_attribution": "knowledge.chunks (SA-61 Hybrid RAG)",
      "latency_ms": 38,
      "error": null
    }
  ],
  "suggested_actions": ["Vérifier mon éligibilité", "Comparer deux filières"],
  "actionPrompt": null,
  "provider": "ollama",
  "model_used": "aya-expanse:8b",
  "latency_ms": 940,
  "used_fallback": false,
  "comprehension_confidence": 0.92,
  "needs_reformulation": false,
  "reformulation_prompt": null,
  "guardrail_triggered": false,
  "guardrail_action": null,
  "actor_stage": "VISITOR",
  "candidate_status": "PROFILING",
  "crag_status": "GROUNDED",
  "has_grounding": true
}
```
* **Ancrage Corrective RAG & Refus Zéro Hallucination (`SA-63`) :**
  * Lorsque la recherche hybride automatique (`SA-61`) s'exécute durant un tour `VISION`, `ChatMessageResponse` expose `crag_status` (`"GROUNDED" | "LOW_CONFIDENCE" | "NO_MATCH"`) et `has_grounding` (`boolean`), et enrichit chaque élément de `citations[]` avec `document_id`, `school_code`, `page_number`, `section_ref` et `relevance_score` tout en conservant une compatibilité ascendante complète (`documentTitle`, `source_document`, `school`, `page`, `section`, `snippet`, `chunk_id`).
  * **Comportement `NO_MATCH` :** Si `crag_status == "NO_MATCH"` (aucun passage officiel pertinent dans `knowledge.chunks`) sur un tour traité par `1.2_Librarian` ou portant sur un fait académique précis (frais, seuils d'admission, dates limites, bourses, prérequis, passerelles, spécialités), `VISION` court-circuite l'appel génératif et renvoie un refus déterministe dans le registre linguistique exact de l'utilisateur (`fr`, `ar`, `ar-TN`, `ar-TN-arabizi`) avec `citations: []`, `crag_status: "NO_MATCH"`, `has_grounding: false` et `used_fallback: true`, en orientant vers le `Responsable` NAU sans jamais inventer de chiffre ni promettre une admission.
  * **Comportement `LOW_CONFIDENCE` :** Si `crag_status == "LOW_CONFIDENCE"`, un avertissement concis invitant à faire confirmer le point par le `Responsable` de l'école visée est ajouté dans la langue détectée.
* **Sélection & Exécution d'Outils Agentiques (`SA-70`) :**
  * Le registre `AgentToolDispatcher` (`backend/app/services/agent_tools_service.py`) expose les 12 outils typés Pydantic v2 de `VISION` (`1.2_Librarian` RAG + catalogue, `1.3_Gatekeeper` éligibilité, `1.4_Reader` statut OCR relevé, `1.5_Advisor` score de compatibilité, `1.6_Registrar` pré-remplissage / soumission outbox / QCM / lecture seule `core.slot`) avec appel de fonctions OpenAI-compatible (`AGENT_LLM_TOOL_CALLING_ENABLED`) et routage déterministe multilingue en repli.
  * Chaque tentative d'appel d'outil est tracée dans `ChatMessageResponse.tool_calls[]` (`tool_name`, `sub_agent`, `permission_level`, `arguments`, `status`, `result_summary`, `source_attribution`, `latency_ms`, `error`).

#### 2.2 `POST /voice-notes/transcribe` & `POST /voice-notes/process` *(Bonus-3 & Bonus-S2-4 Voice-to-RAG)*
* **Étape 1 (`POST /voice-notes/transcribe`, `multipart/form-data`) :** Transcrit un enregistrement vocal (`webm`, `mp4`, `m4a`, `mp3`, `wav`, `ogg` `<= 25 Mo`) via Whisper STT (`whisper-large-v3`, local sans clé ou Groq/OpenAI-compatible) et retourne `VoiceNoteTranscribeResponse` avec `requires_review: true` **sans appeler le LLM avant validation utilisateur**.
* **Étape 2 / Pipeline bout-en-bout (`POST /voice-notes/process`) :**
  * **Mode 1-appel (`multipart/form-data`, Bonus-S2-4) :** Reçoit directement `audio` (`UploadFile`) + `mode` (`auto | derja | ar | fr`) + `campus_scope` (`all | IIT | ISB | ISA`) + `session_id` optionnel → exécute `Whisper STT` → normalisation/expansion bilingue Arabizi/Derja (`SA-96`) → recherche hybride RAG (`SA-61`) → réponse `VISION` citée (`SA-63`) avec conservation de la mémoire conversationnelle Redis (`SA-37`) sur le même `session_id` entre tours vocaux et textuels.
  * **Mode 2-étapes confirmé (`application/json`, `VoiceNoteProcessRequest`) :** Reçoit la transcription relue/corrigée (`final_transcript`, `transcript_id`, `campus_scope`, `mode`, `session_id`) et exécute exactement le même pipeline SA-96 → SA-61 RAG → VISION cité.
  * **Réponse (`VoiceNoteProcessResponse`) :** Retourne `transcript_id`, `final_transcript`, `session_id`/`sessionId`, `reply`/`reply_text`, `citations[]`, `crag_status`, `has_grounding`, `rolling_summary`, `history_turn_count`, `normalized_query`, `guardrail_triggered`, `guardrail_action`, `actor_stage` et `candidate_status`.

---

### Module 3 : Dossier d'Orientation, Recommandation & Rapport Académique (`/orientation` — SA-78 / SA-79 / SA-80)

#### 3.1 Dossier de profilage candidat *(SA-78 — `backend/app/api/v1/endpoints/orientation.py`)*
* **`POST /orientation/dossier` :** Crée ou met à jour le dossier d'orientation du visiteur ou du candidat authentifié.
* **`GET /orientation/dossier` :** Retourne le profil académique déclaré, les écoles ciblées, les parcours préférés et le statut du dossier courant.
* **`PATCH /orientation/dossier` :** Met à jour partiellement les notes déclarées, les préférences ou les parcours sélectionnés. Les champs absents sont conservés; un champ nullable explicitement envoyé à `null` est effacé.
* **Contrôle d'accès « Give or Keep » :**
  * **Visiteur (`VISITOR`) :** session invité signée obligatoire (`smartcampus_guest_session` ou `X-Session-ID`) ; état conservé dans Redis via `GuestSessionService`, protégé par `enforce_guest_chat_rate_limit`.
  * **Candidat (`student` / `candidate` / `candidat`) :** `Authorization: Bearer <JWT>` obligatoire pour l'accès authentifié ; le candidat ne peut lire et modifier que son propre dossier, stocké dans `core.candidate` et `core.candidate_profile`.
  * Les autres rôles reçoivent `403 Forbidden`; une session absente ou expirée est rejetée.
* **Request Schema (`OrientationDossierUpsert`) :** tous les champs sont optionnels pour permettre la création progressive et les mises à jour partielles. `general_average` est compris entre `0` et `20`; les notes matières sont bornées par leur `grade_scale`; `target_schools` accepte `iit`, `isb` et `isa`.
```json
{
  "diploma_level": "BAC",
  "bac_section": "Section déclarée par le candidat",
  "general_average": 15.5,
  "subject_grades": [
    { "subject_name": "Matière déclarée", "grade": 16.0, "grade_scale": 20.0, "coefficient": 2.0 }
  ],
  "target_schools": ["iit", "isb"],
  "preferred_tracks": []
}
```
* **Response `200 OK` (`OrientationDossierResponse`) :**
```json
{
  "actor_stage": "VISITOR",
  "session_id": "7f3b8b1a-9a6a-4d43-a664-984bb3014a02",
  "candidate_id": null,
  "status": "PROFILING",
  "diploma_level": "BAC",
  "bac_section": "Section déclarée par le candidat",
  "general_average": 15.5,
  "subject_grades": [
    { "subject_name": "Matière déclarée", "grade": 16.0, "grade_scale": 20.0, "coefficient": 2.0 }
  ],
  "target_schools": ["iit", "isb"],
  "preferred_tracks": []
}
```
* **Persistance et transitions :** la première création fait avancer `ANONYMOUS` (visiteur) ou `AUTHENTICATED` (candidat) vers `PROFILING`. Le endpoint `POST /orientation/evaluate-eligibility` peut ensuite définir `ELIGIBLE` ou `INELIGIBLE` uniquement à partir du résultat déterministe; la sélection d'un parcours préféré fait avancer un dossier `ELIGIBLE` ou `INELIGIBLE` vers `ORIENTED`. Pour le candidat, les notes sont stockées dans `candidate_profile.facts` et consommées par l'évaluation lorsqu'aucune note VLM n'est disponible; les notes de relevé déjà persistées restent prioritaires. Les statuts d'admission `ADMITTED`, `WAITLIST` et `REJECTED` ne sont jamais assignables par cette API.
* **Erreurs :** `401 Unauthorized` si l'authentification/séance invitée est invalide, `403 Forbidden` pour un rôle non autorisé ou un accès croisé candidat, `404 Not Found` si le dossier n'existe pas pour `GET` ou `PATCH`, `422 Unprocessable Entity` si le payload ou une note est invalide.

#### 3.2 `POST /orientation/evaluate-eligibility` *(Actif — SA-79)*
* **Objectif :** Exécuter en un seul appel le moteur déterministe de prérequis **`1.3_Gatekeeper`** (lu strictement depuis `core.program` et `core.program_prerequisite`, zéro règle inventée) et le scoring transparent `0–100` **`1.5_Advisor`** (`score_compatibilite()`), en retournant les 2 à 3 meilleures filières recommandées avec décomposition par critère et par matière.
* **Contrôle d'accès « Give or Keep », Anti-IDOR & Isolation `school_scope` :**
  * **Visiteur anonyme (`VISITOR`) :** Ouvert sans authentification lorsque les faits académiques sont transmis dans le corps JSON (protégé par `enforce_guest_chat_rate_limit` ; renvoie `401 Unauthorized` si `candidate_id` est fourni sans Bearer JWT).
  * **Candidat authentifié (`student` / `candidate`) :** Peut hydrater son propre `candidate_id` (`CandidateProfile` + `DeclaredGrade` VLM) ; tout accès croisé vers un autre `candidate_id` renvoie `403 Forbidden`.
  * **Personnel NAU (`responsable`, `rh`, `admin`, `direction`) :** Renvoie `404 Not Found` de manière homogène sur un `candidate_id` inexistant. Pour `responsable`, l'isolation **`school_scope`** est appliquée en mode **fail-closed** : tout candidat sans `school_target` (`null`) ou ciblant une autre école renvoie `403 Forbidden`, et le paramètre `school_scope` de la requête est contraint à `actor.school_scope` (rejet `403` en cas de ciblage d'une autre école).
* **Gouvernance HITL :** Les verdicts possibles sont strictement `ELIGIBLE`, `CONDITIONAL_REVIEW` ou `INELIGIBLE` (jamais `ADMITTED`, `WAITLIST` ou `REJECTED`).
* **Support multilingue :** Normalisation Unicode préservant le français, l'anglais, l'arabe standard, la derja tunisienne (écriture arabe) et l'arabizi pour `bac_section`, `subjects[].subject_name`, `diploma_specialty` et `interests`.
* **Request Schema (`EligibilityEvaluationRequest`) :**
```json
{
  "candidate_id": null,
  "entry_track": null,
  "current_diploma_level": "BAC",
  "bac_section": "Bac Mathématiques",
  "diploma_specialty": null,
  "general_average": 15.5,
  "subjects": [
    { "subject_name": "Mathématiques", "grade": 17.5, "grade_scale": 20.0, "coefficient": 4.0 },
    { "subject_name": "Informatique", "grade": 18.0, "grade_scale": 20.0, "coefficient": 2.0 }
  ],
  "interests": ["ia", "logiciel"],
  "school_scope": "all",
  "target_program_codes": [],
  "top_n": 3
}
```
* **Response `200 OK` (`EligibilityEvaluationResponse`) :**
```json
{
  "overall_status": "ELIGIBLE",
  "normalized_entry_track": "bac",
  "normalized_bac_section": "MATH",
  "evaluated_average": 15.5,
  "total_programs_evaluated": 16,
  "eligible_count": 14,
  "conditional_review_count": 0,
  "ineligible_count": 2,
  "recommendations": [
    {
      "rank": 1,
      "program_id": "4e8c9d10-1234-4a5b-8c9d-0123456789ab",
      "program_code": "IIT-LIC-INFO",
      "program_title": "Licence en Sciences de l'Informatique",
      "school_code": "iit",
      "degree_level": "licence",
      "degree_title": "Licence en Sciences Informatiques",
      "duration_years": 3,
      "eligibility_verdict": "ELIGIBLE",
      "compatibility_score": 87.4,
      "score_breakdown": [
        { "criterion": "subject_alignment", "weight": 0.4, "raw_score": 91.5, "weighted_points": 36.6, "detail": "..." },
        { "criterion": "general_average", "weight": 0.25, "raw_score": 84.25, "weighted_points": 21.06, "detail": "..." },
        { "criterion": "domain_interests", "weight": 0.25, "raw_score": 79.0, "weighted_points": 19.75, "detail": "..." },
        { "criterion": "eligibility_alignment", "weight": 0.1, "raw_score": 100.0, "weighted_points": 10.0, "detail": "..." }
      ],
      "subject_matches": [
        { "subject_name": "Mathématiques", "normalized_subject": "MATH", "grade_out_of_20": 17.5, "effective_weight": 6.25, "relevant_to_program": true }
      ],
      "explanation": "Score de compatibilité 87.4/100 (ELIGIBLE)...",
      "source_document": "https://iit.tn/test/procedure-et-frais-dinscription/"
    }
  ],
  "gatekeeper_results": [],
  "missing_profile_fields": [],
  "hitl_notice": "Pré-évaluation indicative générée à partir des règles officielles du catalogue NAU (1.3_Gatekeeper & 1.5_Advisor). La décision finale d'admission (ADMITTED / WAITLIST / REJECTED) appartient exclusivement au NAU Responsable humain."
}
```

#### 3.3 `GET /orientation/report/{candidate_id}` *(Actif — SA-80)*
* **Objectif :** Générer le rapport d'orientation étudiant consolidé combinant le profil académique (`CandidateProfile`), le comparatif notes déclarées vs relevé VLM (`1.4_Reader`), le top 2–3 des filières recommandées avec scores de compatibilité (`SA-79`), le détail des règles de prérequis vérifiées (`1.3_Gatekeeper`) et la checklist des pièces requises pour la préinscription (`ACADEMIC_PROFILE`, `RELEVE_BAC` / `RELEVE_UNIVERSITAIRE` confirmé, consentement `INPDP_CONSENT` `ADMISSION_FOLLOWUP`, et `DIPLOME_OU_EQUIVALENCE` pour les passerelles).
* **Contrôle d'accès :** Authentification JWT requise (`401 Unauthorized` si anonyme). Un candidat (`student`/`candidate`) ne peut consulter que son propre `{candidate_id}` (`403 Forbidden` en anti-IDOR). Un `responsable` est cloisonné en mode fail-closed à son `actor.school_scope` (`403 Forbidden` sur une autre école ou un candidat non assigné). Le personnel autorisé reçoit `404 Not Found` sur un UUID inconnu.
* **Gouvernance HITL :** Retourne uniquement un verdict d'éligibilité indicatif (`ELIGIBLE | CONDITIONAL_REVIEW | INELIGIBLE`) et `hitl_notice` rappelant que la décision finale (`ADMITTED | WAITLIST | REJECTED`) appartient exclusivement au `NAU Responsable` humain.

#### 3.4 Routes de compatibilité héritées *(Contrat historique)*
* Les routes distinctes `POST /orientation/check-eligibility` et `POST /orientation/recommend` initialement prévues dans le schéma v2 sont unifiées par **`POST /orientation/evaluate-eligibility`** (`SA-79`), qui expose simultanément `gatekeeper_results[]` (`1.3_Gatekeeper`) et `recommendations[]` (`1.5_Advisor`).

---

### Module 4 : Extraction VLM des Relevés & Préinscription (`/documents`, `/enrolment`)

#### 4.1 Endpoints VLM Actifs (`Bonus-1`, `Bonus-2` & `Bonus-S2-1` — `backend/app/api/v1/endpoints/documents.py`)
* **Contrôle d'accès :** Exige `Authorization: Bearer <JWT>` (`role` dans `candidate`, `candidat`, `student` — restreints à leur propre `candidate_id` — ou personnel `responsable`, `rh`, `admin`). Rejette tout `VISITOR` avec `401 Unauthorized`.
* **`GET /documents/vlm/health` :** Retourne l'état du VLM local Ollama (`VLM_PROVIDER=ollama`, `VLM_MODEL=qwen2.5vl:7b`) ou compatible OpenAI (ex. Groq `qwen/qwen3.8-27b`), la taille max (`10 Mo`) et les MIME supportés (`PNG`, `JPEG`, `WEBP`, `PDF`).
* **`POST /documents/extract-bac-transcript` (`multipart/form-data`) :** Extrait un relevé du Bac tunisien (`RELEVE_BAC`) ou universitaire auto-détecté (`RELEVE_UNIVERSITAIRE`) en `BacTranscriptExtractionResult` (masquage INPDP `student_name: null`, recalcul pondéré et drapeaux `< 0.85`).
* **`POST /documents/extract-university-transcript` (`multipart/form-data`, `Bonus-S2-1`) :** Spécialisé pour les relevés universitaires (`Licence L1–L3`, `DUT`, `Cycle Préparatoire`, `Master M1`) requis pour les passerelles Bac+3 IIT et Master ISB — extrait `diploma_stage`, `diploma_category`, `program_title`, `credits_acquired`/`credits_total` avec validation ECTS (`0–180`), `semester_averages` (`S1`/`S2`), `key_technical_modules` et normalisation des matières universitaires (`Algorithmique`, `Bases de données`, `Réseaux`, `Mathématiques`, `Gestion`, `Comptabilité`, `Big Data & IA`, `Stage / PFE`, etc.) sous protection INPDP (`pii_redacted: true`, `student_name: null`).
* **`POST /documents/extract-transcript` (`multipart/form-data`, `Bonus-S2-1`) :** Endpoint unifié prenant en charge Bac et relevés universitaires via `transcript_type` (`auto | bac | university`) et `expected_stage` optionnel, avec parseur PDF numérique hors-ligne auto-détectant Bac vs Université.
* **`POST /documents/extract-and-sync-transcript` (`multipart/form-data`) :** Exécute en un seul appel l'extraction VLM (`transcript_type: auto | bac | university`) **et** la persistance PostgreSQL (`core.document`, `core.candidate_profile`, `core.declared_grades`, `core.audit_log`).
  * Lorsque le candidat authentifié confirme un relevé sans anomalie de confiance ou de cohérence, la réponse ajoute `preinscription_prefill` : les champs académiques confirmés, les programmes dont le verdict SA-79 est `ELIGIBLE`, leurs scores de compatibilité et le statut d'éligibilité. Un relevé `PENDING` ou `MISMATCH_RH` n'est pas évalué automatiquement.
* **`POST /documents/sync-transcript-profile` (`application/json`) :** Persiste ou confirme (`confirmed_by_student: true`) un `BacTranscriptExtractionResult` existant (`CONFIRMED_BY_STUDENT`, sans jamais écraser un drapeau `MISMATCH_RH` ou une anomalie ECTS). En cas de confirmation valide par un candidat, retourne aussi `preinscription_prefill` et son évaluation SA-79.
* **`GET /documents/my-transcript-profile` :** Restitue le profil académique synchronisé, les documents VLM, les notes persistées et les drapeaux `low_confidence_fields`.

* **Response `200 OK` (`TranscriptProfileSyncResponse` sur `/documents/extract-and-sync-transcript`) :**
```json
{
  "candidate_id": "9f8e7d6c-5432-10ab-cdef-1234567890ab",
  "document_id": "d9e8f7a6-5432-10fe-dcba-0987654321ba",
  "document_type": "RELEVE_UNIVERSITAIRE",
  "diploma_stage": "L3",
  "verification_status": "PENDING",
  "profile_updated": true,
  "current_education_level": "LICENCE",
  "current_specialty": "Licence en Science de l'Informatique : Big Data et Analyse de Données",
  "declared_overall_avg": 12.98,
  "grades_persisted_count": 6,
  "overall_confidence": 0.96,
  "min_confidence": 0.91,
  "discrepancy_detected": false,
  "needs_manual_review": false,
  "low_confidence_flags": [],
  "warnings": [],
  "synced_at": "2026-11-28T10:12:00Z"
}
```

#### 4.2 Préinscription `1.6_Registrar` *(SA-82)*
* **`GET /preinscriptions/prefill`** (`200 OK`, rôle `student`) : Lit le dernier relevé `RELEVE_BAC` ou `RELEVE_UNIVERSITAIRE` du candidat authentifié, exige son statut `CONFIRMED_BY_STUDENT` ou `VERIFIED`, puis utilise les notes `core.declared_grades` liées à ce document pour exécuter `evaluate_eligibility_and_compatibility()` (`SA-79`). Retourne `bac_section`, `diploma_stage`, `general_average`, `key_subject_grades`, `top_eligible_programs` (verdict `ELIGIBLE` uniquement), `eligibility_status` et `verification_status`. Les prérequis sont lus exclusivement du catalogue officiel en base; la réponse reste une pré-évaluation et ne constitue jamais une décision d'admission.
* **Préconditions et erreurs du préremplissage :** `401 Unauthorized` si non authentifié; `403 Forbidden` pour un rôle non candidat ou un accès croisé; `404 Not Found` si le profil candidat authentifié est absent; `409 Conflict` avec `CONFIRMED_TRANSCRIPT_REQUIRED`, `TRANSCRIPT_CONFIRMATION_REQUIRED` ou `TRANSCRIPT_REVIEW_REQUIRED` si aucun relevé n'existe, si le dernier relevé n'est pas confirmé ou s'il requiert une revue RH.
* Après confirmation via `POST /documents/extract-and-sync-transcript` ou `POST /documents/sync-transcript-profile`, le backend exécute ce même préremplissage dans la transaction de synchronisation et l'inclut sous `preinscription_prefill` dans la réponse. Les uploads non confirmés et ceux nécessitant une revue RH ne déclenchent pas le calcul.
* **`POST /preinscriptions/coherence-check`** (`200 OK`, rôle `student`, `Bonus-S2-3`) : Compare les données déclarées (`declared_average`, `declared_bac_section`, `declared_diploma_stage`, `declared_session_year`) au dernier relevé VLM (`core.document` / `core.declared_grades`). Signale tout écart (`> 0.25` sur la moyenne ou section/niveau/session différent) en `MISMATCH_RH` avec audit sans PII et alerte sur le brief Responsable, sans jamais rejeter automatiquement le candidat (HITL).
* **`POST /preinscriptions`** (`201 Created`) : Soumission authentifiée avec `program_id` et `school_code` (`iit | isb | isa`) et contrôle de cohérence documentaire optionnel (`coherence_report`). Le backend exige un consentement INPDP `ADMISSION_FOLLOWUP` encore accordé, un niveau d'études renseigné et un relevé `RELEVE_BAC` ou `RELEVE_UNIVERSITAIRE` confirmé par le candidat. Une seule préinscription par candidat et école est autorisée.
* **Écriture atomique :** crée `core.preinscription` et le dossier dans la table existante `<school>.dossiers`, met à jour `core.candidate.status` vers `PREINSCRIBED`, puis écrit l'audit sans PII et l'événement `core.outbox` `"pre-inscription submitted"` pour JARVIS dans la même transaction. Le `program_id` doit désigner un programme actif de l'école demandée. Aucun agent n'émet une décision d'admission.
* **`GET /preinscriptions/me`** (`200 OK`) : Liste exclusivement les préinscriptions du candidat authentifié; le statut retourné est lu depuis le dossier de l'école.
* **Erreurs :** `401 Unauthorized` si non authentifié; `403 Forbidden` si le rôle/consentement ne convient pas; `409 Conflict` si un dossier existe déjà ou si la transition de statut est interdite; `422 Unprocessable Entity` si le programme, le profil ou le relevé ne satisfait pas les conditions.

#### 4.3 Sessions QCM Interactives Adaptatives (`1.6_Registrar` — SA-87)
* **`POST /qcm/sessions/start`** (`201 Created`) : Démarre une session QCM adaptative de `5` à `10` questions (`school_code`, `question_count`, `filiere` optionnelle) pour un candidat authentifié `PREINSCRIBED` depuis la banque validée `SA-86`, en stockant l'état actif dans Redis (`qcm:session:{session_id}`) et en **masquant strictement `correct_option` et `explanation`** dans toutes les réponses client (anti-triche).
* **`GET /qcm/sessions/{session_id}`** (`200 OK`) : Retourne l'avancement, la difficulté adaptée courante (`easy | medium | hard`) et la question en cours (accès exclusif au candidat propriétaire ; `403 Forbidden` en cas d'accès croisé).
* **`POST /qcm/sessions/{session_id}/answer`** (`200 OK`) : Enregistre une réponse progressive (`question_id`, `selected_option`), évalue la justesse côté serveur uniquement sans exposer la correction, adapte la difficulté de la question suivante (`easy <-> medium <-> hard`) et équilibre les catégories (`logical_reasoning`, `domain_prerequisites`, `academic_motivation`).
* **`POST /qcm/sessions/{session_id}/submit`** (`200 OK`) : Finalise la session (après réponses progressives ou soumission groupée), persiste atomiquement `<school>.qcm_results`, fait passer `core.candidate`, `core.preinscription` et `<school>.dossiers` à `QCM_DONE`, écrit l'audit sans PII et insère l'événement `core.outbox` `"qcm_completed"` pour JARVIS (avec synthèse d'évaluation `SA-88` sans jamais exposer la clé de réponse ni émettre de décision d'admission).

#### 4.4 Évaluation Automatisée QCM & Bilan Entretien Responsable NAU (`1.6_Registrar` — SA-88)
* **`POST /qcm/evaluate`** (`200 OK`, rôle `student`) : Corrige de façon déterministe les réponses soumises contre le corrigé officiel `SA-86` (`0` erreur de clé), calcule le score global (`0–100`), les sous-scores par catégorie (`logical_reasoning`, `domain_prerequisites`, `academic_motivation`) et par difficulté (`easy`, `medium`, `hard`), génère un diagnostic qualitatif (`strengths`, `areas_to_probe_in_interview`, `summary_text`), persiste `<school>.qcm_results` et `core.candidate_profile.facts["qcm_evaluation"]`, fait transiter le statut vers `QCM_DONE`, trace `qcm.evaluated` dans `core.audit_log` (sans PII) et émet l'événement outbox `"qcm_completed"` pour JARVIS. **Conformité HITL stricte** : `is_admission_decision = false`, `admission_decision = null`, aucune décision `ADMITTED | WAITLIST | REJECTED` générée.
* **`GET /qcm/results/{qcm_result_id}/report?school_code=iit|isb|isa`** & **`GET /qcm/candidates/{candidate_id}/report?school_code=iit|isb|isa`** (`200 OK`, rôles `responsable`, `admin`, `direction`) : Retourne le bilan structuré de préparation à l'entretien pour le **Responsable NAU** humain sous cloisonnement fail-closed `actor.school_scope` (`403 SCHOOL_SCOPE_FORBIDDEN` si périmètre différent ou absent).

---

### Module 5 : Prise de Rendez-vous & Créneaux d'Entretien (`/appointments` — `JARVIS 2.1_Scheduler`, Actif `SA-83`)

* **`GET /appointments/slots` :** Liste les créneaux `FREE` publiés dans `core.slot` (filtres `school_code`, `responsable_id`, `from_time`, `to_time`, `include_booked` réservé au staff) et libère automatiquement les verrous `HELD` expirés (`held_until <= NOW()`). Lecture publique sans PII (Give-or-Keep) ; les comptes `responsable` sont automatiquement cloisonnés à leur `school_scope`.
* **`POST /appointments/slots/{slot_id}/hold` :** Verrouillage temporaire atomique `FREE -> HELD` (`SELECT ... FOR UPDATE`, TTL configurable 1–60 min, défaut 10 min). Authentification JWT requise (`401` si anonyme).
* **`POST /appointments/book` :** Réservation atomique `FREE -> HELD -> BOOKED` (ou `HELD -> BOOKED` pour le même candidat) via `SELECT ... FOR UPDATE` + `uq_slot_responsable_start` + `uq_appointment_active_slot` (`0` double réservation ; `409 SLOT_UNAVAILABLE` en cas de concurrence). Supporte `idempotency_key` pour rejeu idempotent (`idempotent_replay: true`), fait transiter `candidate.status` vers `SCHEDULED` (sans jamais modifier `ADMITTED | WAITLIST | REJECTED`), bloque si `candidate.owner` commence par `RH:` (`409 RH_OWNERSHIP_ACTIVE`), et journalise `core.appointment_event`, `core.audit_log` (sans PII) et `core.outbox` (`appointment_booked`).
* **`GET /appointments/my` & `GET /appointments/{appointment_id}` :** Consultation des rendez-vous avec anti-IDOR strict (`student` limité à son propre `candidate_id`) et cloisonnement `school_scope` fail-closed pour `responsable`.
* **`POST /appointments/{appointment_id}/reschedule` :** Échange atomique d'ancien et nouveau créneaux (verrouillés en ordre UUID croissant anti-deadlock), plafonné à **2 reports maximum** (`reschedules <= 2`). À la **3e tentative** (`reschedules >= 2`), passe `appointment.state` et `candidate.status` à `ESCALATED`, bascule `candidate.owner = "RH:unassigned"`, ouvre automatiquement un ticket `OPEN` dans `core.rh_ticket` (`reason_code = "RESCHEDULE_LIMIT_EXCEEDED"`), journalise l'audit/outbox et retourne **`422 Unprocessable Entity`** (`error_code: "RESCHEDULE_LIMIT_EXCEEDED"` avec `rh_ticket_id`).
* **`POST /appointments/{appointment_id}/cancel` :** Annule le rendez-vous (`CANCELLED`), libère immédiatement le créneau dans `core.slot` (`FREE`), et enregistre `core.appointment_event`, `core.audit_log` et `core.outbox` (`appointment_cancelled`) sans jamais annuler le dossier candidat.

---

### Module 6 : Support d'Exceptions RH (`/rh` — Contrat Sprint 3)

* **`GET /rh/tickets`**, **`PATCH /rh/tickets/{id}/claim`**, **`POST /rh/tickets/{id}/resolve` :** Gestion des cas d'exception par `Human RH`. Le `claim` bascule `owner = "RH:<user_id>"` et suspend immédiatement les relances automatisées de `JARVIS`.

---

### Module 7 : Portail `Responsable`, Fiche Synthétique 1-Page & Décision HITL Exclusive (`/responsable`)

* **`GET /responsable/dossiers` *(Actif — SA-80)* :** Liste en direct depuis PostgreSQL les dossiers candidats (retourne un tableau JSON `ResponsableDossierItem[]` directement compatible avec `CandidateDossier[]` dans `frontend/src/services/responsable-service.ts`, incluant `id`, `candidateNumber`, `fullName`, `targetSchool`, `targetTrack`, `status`, `declaredOrientationScore`, `releveOcrConfidence`, `qcmScore` sur `/10`, `interviewSlot`, `briefSummary`, `humanDecision`, `submittedAt`). Filtres optionnels `?school=IIT|ISB|ISA|ALL` et `?status=...`. Cloisonnement strict fail-closed par `actor.school_scope` pour `responsable` (`403 Forbidden` si ciblage hors périmètre ou `school_scope` manquant ; `401` si anonyme ; `403` pour un compte `student`).
* **`GET /responsable/dossiers/{candidate_id}` *(Actif — SA-80)* :** Retourne la fiche résumée d'un dossier (résolution par `candidate_id` ou `<school>.dossiers.id`) sous le même verrou RBAC et `school_scope`.
* **`GET /responsable/dossiers/{candidate_id}/brief` & alias `GET /responsable/candidates/{candidate_id}/brief` *(Actif — SA-80)* :** Génère la **Fiche Synthétique 1-Page (`CandidateExecutiveBriefResponse`)** agrégeant :
  * statut de vérification VLM (`1.4_Reader` : confiance globale/minimale, champs `< 0.85`, écarts `MISMATCH_RH`) et tableau comparatif notes déclarées vs extraites ;
  * verdict d'éligibilité indicatif (`1.3_Gatekeeper`) et top 2–3 des filières recommandées avec scores de compatibilité (`1.5_Advisor` / `SA-79`) ;
  * synthèse des résultats QCM (`<school>.qcm_results`, score `%` et `/10`, ventilation par catégorie `SA-87` / `SA-88`) ;
  * créneau d'entretien planifié (`core.appointment` / `core.slot`), drapeaux objectifs d'aide à la décision (`decision_support_flags`), pistes de questions d'entretien (`interview_talking_points`), synthèse Markdown 1-page (`executive_summary_markdown`) et lecture seule d'une éventuelle décision humaine existante (`existing_human_decision`).
  * Persiste/actualise automatiquement `<school>.briefs` lorsqu'un dossier soumis existe (`?persist=true` par défaut) sans jamais écrire dans `<school>.decisions` ni modifier `core.candidate.status` vers `ADMITTED | WAITLIST | REJECTED` (**HITL strict**).
* **`POST /responsable/slots` *(Contrat Sprint 3)* :** Publication des créneaux d'entretien par le `Responsable` (`school_scope` `iit | isb | isa`).
* **`POST /responsable/dossiers/{id}/decision` & `POST /responsable/candidates/{id}/decision` *(HITL Exclusif — Contrat Sprint 3)* :**
  * **Note d'alignement Frontend <-> Backend :** Le service frontend (`frontend/src/services/responsable-service.ts`) cible la ressource dossier `/responsable/dossiers/{dossierId}/decision` tandis que les diagrammes de gouvernance référencent également `/responsable/candidates/{candidateId}/decision`. Lors de l'implémentation backend Sprint 3, le routeur `/responsable` exposera les deux routes (résolvant de façon équivalente le dossier actif de l'école du `Responsable`) sous le même verrou RBAC + RLS strict : **seul `role == "responsable"` avec `school_scope` correspondant à l'école du dossier peut signer `ADMITTED`, `WAITLIST` ou `REJECTED`** (tout agent IA ou autre rôle reçoit `403 Forbidden`).

---

### Module 8 : Catalogue Académique — Consultation Publique & CRUD `Responsable` (`/catalog`)

#### 8.1 Endpoints Publics Actifs (`backend/app/api/v1/endpoints/catalog.py`)
* **`GET /catalog/schools?is_active=true` :** Liste `list[PublicSchoolResponse]` (`iit`, `isb`, extension `isa`).
* **`GET /catalog/programs` :** Filtres `school_code`, `degree_level`, `study_mode`, `search`, `is_active`, `limit`, `offset`. Retourne `ProgramListResponse` (`{ total, items }`) :
```json
{
  "total": 16,
  "items": [
    {
      "id": "4e8c9d10-1234-4a5b-8c9d-0123456789ab",
      "code": "IIT-ING-GLID",
      "school_code": "iit",
      "title": "Génie Logiciel et Informatique Décisionnelle",
      "degree_level": "cycle_ingenieur",
      "degree_title": "Diplôme National d'Ingénieur",
      "duration_years": 3,
      "study_modes": ["plein_temps"],
      "description": "Formation d'ingénieurs en architecture logicielle, données et IA.",
      "source_document": "https://iit.tn/formation/genie-logiciel-et-informatique-decisionnelle/",
      "is_active": true
    }
  ]
}
```
* **`GET /catalog/programs/compare?program_ids=IIT-ING-GLID&program_ids=IIT-ING-SDIA` :** Comparaison côte à côte (`2` à `4` formations).
* **`GET /catalog/programs/{program_id}`**, **`GET /catalog/programs/{program_id}/prerequisites`**, **`GET /catalog/programs/{program_id}/fees`**, **`GET /catalog/campaigns`**.

#### 8.2 Endpoints CRUD de Gestion du Catalogue (`backend/app/api/v1/endpoints/catalog_management.py`)
* **CRUD Formations, Prérequis, Frais & Campagnes (`Depends(require_catalog_manager)`) :** Autorisé au **`Responsable`** cloisonné sur son `school_scope` (`iit | isb | isa`) ainsi qu'au rôle technique `admin` :
  * `POST /catalog/programs`, `PATCH /catalog/programs/{program_id}`, `DELETE /catalog/programs/{program_id}`
  * `POST /catalog/programs/{program_id}/prerequisites`, `PATCH /catalog/prerequisites/{prerequisite_id}`, `DELETE /catalog/prerequisites/{prerequisite_id}`
  * `POST /catalog/programs/{program_id}/fees`, `PATCH /catalog/fees/{fee_id}`, `DELETE /catalog/fees/{fee_id}`
  * `POST /catalog/campaigns`, `PATCH /catalog/campaigns/{campaign_id}`, `DELETE /catalog/campaigns/{campaign_id}`
* **Registre racine d'écoles (`Depends(require_catalog_admin)`) :** `POST /catalog/schools` et `PATCH /catalog/schools/{school_code}` sont réservés exclusivement au rôle racine `admin`.

---

### Module 9 : Gestion du Corpus Officiel RAG & Synchronisation (`/knowledge/documents`)

Implémenté dans `backend/app/api/v1/endpoints/knowledge.py` (`SA-49`, `SA-50`, `SA-56`) et adossé à `core.documents`, `core.document_versions`, `core.document_sync_jobs` (`embedding_model = 'bge-m3'`) et `knowledge.chunks` (`vector(1024)`) :

* **`GET /knowledge/documents` :** Liste paginée (`{ items, total, page, page_size }`) filtrable par `school_code` (`iit | isb | isa | nau_common`), `index_status` et `is_published`.
* **`POST /knowledge/documents` (`multipart/form-data`) :** Création/upload d'un document officiel (`code` `^[A-Za-z0-9._-]+$`, `title`, `school_code`, `doc_type`, `is_published`, `file` ou `content`). Réservé à `responsable` (cloisonné à son `school_scope`) et `admin` (`direction` reçoit `403 Forbidden`).
* **`POST /knowledge/documents/check-changes` :** Simulation dry-run `SHA-256` et diff métadonnées/texte sans écriture DB.
* **`GET /knowledge/documents/{document_id}`**, **`PATCH /knowledge/documents/{document_id}`**, **`DELETE /knowledge/documents/{document_id}`** (`?purge_storage=false`).
* **`GET /knowledge/documents/{document_id}/download`** & **`GET /knowledge/documents/{document_id}/versions/{version_number}/download`** (avec en-tête `ETag` `SHA-256`).
* **`POST /knowledge/documents/{document_id}/versions`**, **`GET /knowledge/documents/{document_id}/versions`**, **`POST /knowledge/documents/{document_id}/versions/{version_number}/activate`** (promotion atomique ou rollback).
* **`GET /knowledge/documents/{document_id}/sync-jobs`** & **`GET /knowledge/documents/sync-jobs/{job_id}/logs`**.
* **Synchronisation CLI du corpus officiel `https://iit.tn/` :** Les 42 documents Markdown scrapés dans `backend/data/corpus/iit/` sont synchronisés de manière idempotente via `backend/scripts/sync_iit_corpus.py`.

---

### Module 10 : Questions-Réponses RAG & Citations Structurées (`/rag` — `SA-63`)

Implémenté dans `backend/app/api/v1/endpoints/rag.py`, `backend/app/services/rag_qa_service.py` et `backend/app/schemas/rag.py`, ce module expose directement le sous-agent `1.2_Librarian` adossé à la recherche hybride `pgvector` (`vector(1024)`, `bge-m3`) + recherche plein texte PostgreSQL `TSVECTOR` fusionnée par RRF (`SA-61`), à la sélection sous budget de jetons (`SA-62`) et aux garde-fous d'entrée/sortie (`SA-46`).

#### 10.1 `GET /rag/health`
* **Objectif :** Sonde de disponibilité agrégée de la pile RAG Q&A combinant l'état du fournisseur LLM local (`LlmHealthResponse`), du service d'embeddings `bge-m3`, du reranker Cross-Encoder (`BAAI/bge-reranker-v2-m3`) et des seuils Corrective RAG configurés.
* **Contrôle d'accès :** Public (`VISITOR`, `CANDIDATE`, `RESPONSABLE`).
* **Response `200 OK` (`RagHealthResponse`) :**
```json
{
  "status": "ready",
  "llm": {
    "status": "ready",
    "provider": "ollama",
    "model": "aya-expanse:8b",
    "base_url": "http://host.docker.internal:11434",
    "api_key_configured": false,
    "fallback_enabled": true
  },
  "embedding": {
    "status": "ready",
    "provider": "ollama",
    "model": "bge-m3",
    "dimension": 1024,
    "base_url": "http://host.docker.internal:11434/v1",
    "fallback_to_mock": true
  },
  "reranker_model": "BAAI/bge-reranker-v2-m3",
  "reranker_enabled": false,
  "min_relevance_score": 0.25,
  "strong_relevance_score": 0.55
}
```

#### 10.2 `POST /rag/ask`
* **Objectif :** Produire une réponse factuelle strictement ancrée dans les passages officiels publiés de `knowledge.chunks` (`sub_agent: "1.2_Librarian"`), accompagnée de marqueurs `[Source 1]..[Source N]` alignés sur la liste structurée `citations[]` et d'un verdict Corrective RAG (`GROUNDED`, `LOW_CONFIDENCE` ou `NO_MATCH`).
* **Contrôle d'accès « Give or Keep » & Limitation de débit invité :**
  * **Accès public sans compte (`VISITOR`) :** Ouvert sans authentification préalable (`actor_stage: "VISITOR"`), protégé par le limiteur de débit invité `enforce_guest_chat_rate_limit` (cookie signé `smartcampus_guest_session`, `X-Session-ID` ou IP cliente ; renvoie `429 Too Many Requests` en cas de dépassement du quota).
  * **Accès authentifié optionnel (`CANDIDATE` / `RESPONSABLE`) :** Si `Authorization: Bearer <JWT>` est fourni et valide, l'endpoint résout `actor_stage` via `resolve_actor_stage` sans appliquer le quota anonyme.
* **Request Schema (`RagAskRequest`) :**
  * `question` *(ou alias d'entrée `query`)* : `string` obligatoire (`1..4000` caractères, nettoyée par `strip()`, `422` si vide/blanche).
  * `campus_scope` : `"all" | "IIT" | "ISB" | "ISA" | "iit" | "isb" | "isa" | "nau_common"` (défaut `"all"`).
  * `category` : `string | null` (défaut `null`, ex. `"program_catalog"`, `"admissions_guide"`).
  * `language_hint` : `"auto" | "fr" | "derja" | "arabizi"` (défaut `"auto"`).
  * `top_k` : `integer` (`1..20`, défaut `5`).
  * `min_score` : `number | null` (`0.0..1.0`, défaut `null`, surcharge optionnelle du seuil minimal CRAG).
  * `include_nau_common` : `boolean` (défaut `true`, inclut le socle transversal `nau_common` lors d'un filtrage par école).
  * `enable_rerank` : `boolean | null` (défaut `null`, surcharge optionnelle du reranking Cross-Encoder).
  * `max_context_tokens` : `integer` (`256..4000`, défaut `1500`, budget strict d'injection de contexte `SA-62`).
```json
{
  "question": "Quelles sont les spécialités du cycle ingénieur génie informatique à l'IIT ?",
  "campus_scope": "IIT",
  "category": null,
  "language_hint": "auto",
  "top_k": 5,
  "min_score": null,
  "include_nau_common": true,
  "enable_rerank": null,
  "max_context_tokens": 1500
}
```
* **Response `200 OK` — Cas Ancré (`RagAskResponse`, `crag_status = "GROUNDED"`) :**
```json
{
  "question": "Quelles sont les spécialités du cycle ingénieur génie informatique à l'IIT ?",
  "normalized_query": "quelles sont les specialites du cycle ingenieur genie informatique a l'iit ?",
  "answer": "Le cycle ingénieur en Génie Informatique à l'IIT propose notamment les parcours Génie Logiciel et Informatique Décisionnelle ainsi que Science des Données et Intelligence Artificielle [Source 1]. Toute décision finale d'admission demeure soumise à la validation humaine du Responsable pédagogique.",
  "sub_agent": "1.2_Librarian",
  "campus_scope": "IIT",
  "detected_language": "fr",
  "detected_dialect": "French",
  "crag_status": "GROUNDED",
  "has_grounding": true,
  "refused": false,
  "refusal_reason": null,
  "citations": [
    {
      "index": 1,
      "document_id": "4c92a7b1-2c10-49f1-8d3a-7f12e019ab34",
      "chunk_id": "8a11f0e2-3d44-4b88-9c12-5a66e71209bc",
      "source_document": "Formations IIT — Cycle Ingénieur Génie Informatique",
      "document_code": "IIT_ING_GI",
      "school_code": "iit",
      "category": "program_catalog",
      "page_number": 1,
      "section_ref": "Options et parcours habilités",
      "snippet": "Le département Génie Informatique prépare au diplôme national d'ingénieur à travers des spécialités dédiées au génie logiciel, à l'informatique décisionnelle et à l'intelligence artificielle.",
      "relevance_score": 0.8914,
      "dense_score": 0.864,
      "lexical_score": 0.9188
    }
  ],
  "total_candidates": 5,
  "reranker_used": false,
  "guardrail_triggered": false,
  "guardrail_action": null,
  "provider": "ollama",
  "model_used": "aya-expanse:8b",
  "used_fallback": false,
  "retrieval_latency_ms": 42,
  "total_latency_ms": 815,
  "actor_stage": "VISITOR"
}
```
* **Response `200 OK` — Cas Hors Corpus ou Bloqué Garde-Fou (`crag_status = "NO_MATCH"`, `refused = true`) :**
  * Si aucun passage du corpus officiel n'atteint le seuil de pertinence (`refusal_reason: "NO_OFFICIAL_CORPUS_MATCH"`) ou si le garde-fou d'entrée bloque la requête (injection de prompt, tentative de contournement HITL), aucun appel LLM n'est effectué et `citations` reste vide (`[]`) :
```json
{
  "question": "Quel est le tarif exact du parking souterrain à l'IIT ?",
  "normalized_query": "Quel est le tarif exact du parking souterrain à l'IIT ?",
  "answer": "Je ne dispose d'aucun passage officiel dans le corpus actuel de NAU (IIT / ISB / ISA) permettant de confirmer cette information. Afin de ne jamais inventer de frais, seuils d'admission, dates limites ou conditions non vérifiées, je ne peux pas répondre sans source officielle. Veuillez confirmer directement auprès du NAU Responsable ou du secrétariat administratif de l'établissement.",
  "sub_agent": "1.2_Librarian",
  "campus_scope": "all",
  "detected_language": "fr",
  "detected_dialect": "French",
  "crag_status": "NO_MATCH",
  "has_grounding": false,
  "refused": true,
  "refusal_reason": "NO_OFFICIAL_CORPUS_MATCH",
  "citations": [],
  "total_candidates": 0,
  "reranker_used": false,
  "guardrail_triggered": false,
  "guardrail_action": null,
  "provider": "crag_guard",
  "model_used": "deterministic-refusal",
  "used_fallback": true,
  "retrieval_latency_ms": 18,
  "total_latency_ms": 19,
  "actor_stage": "VISITOR"
}
```
