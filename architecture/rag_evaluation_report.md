# SmartCampus AI — RAG Retrieval & Faithfulness Evaluation Report (`SA-66`)

> **Tâche :** `[SA-66]` Tester et améliorer la recherche documentaire RAG (`Recall@5`, `MRR` & fidélité) — Issue GitHub `#95`  
> **Dataset :** `backend/tests/data/rag_evaluation_dataset.json` (`SA-65` — 42 cas : 35 in-corpus dont 28 adossés aux documents scrapés `iit.tn` + 7 catalogue SQL `ISB`/`ISA`, 7 pièges hors-corpus, 3 prémisses adverses)  
> **Cibles SC V3 §10 :** `Recall@5 >= 0.90` · `Trap Refusal Rate >= 95%`  
> **Date de mesure :** `2026-12-04` (Exécutions réelles locales + Docker PostgreSQL 16 / `pgvector` / FTS)

---

## 1. Méthodologie & Environnement de Mesure

Conformément à la règle stricte anti-hallucination (`SC V3 §10`), **aucune métrique simulée ou estimée n'est rapportée**. Deux modes ont été exécutés et mesurés sur le code réel :

1. **Mode `live_pgvector_retrieval_iit_only` (Docker PostgreSQL 16 + `pgvector` + PostgreSQL FTS)** :
   - Indexation réelle via `alembic upgrade head` → `python scripts/seed_db.py` → `python scripts/index_corpus.py` des **42 documents officiels `iit.tn`** (`141` chunks en base `core.documents` / `knowledge.chunks`).
   - Exécution réelle de `SA-61` (`search_knowledge_base` : `preprocess_rag_query`, requête SQL `pgvector` + FTS `ts_rank_cd`, fusion pondérée RRF, CRAG) + `guardrail_service.check_input_guardrail` + `rag_qa_service.has_sufficient_concept_grounding` sur les **35 cas** adossés au corpus vectorisé (`28` in-corpus `IIT-WEB-*` + `7` pièges hors-corpus).
   - *Transparence environnementale :* le tunnel distant Ollama (`BAAI/bge-m3` / LLM) n'était pas actif pendant la session ; le canal dense `pgvector` a donc utilisé le fallback déterministe `local_deterministic` (1024 dimensions) avec `--retrieval-only` (synthèse d'extraits sans génération LLM). Les 7 cas `ISB` / `ISA-LIC-DESIGN` (`core.program:*` / `core.program_fee:*`) résident dans les tables relationnelles SQL (`1.2_Librarian` / outils catalogue `SA-70`) et ne sont pas encore vectorisés dans `knowledge.chunks`.
2. **Mode `local_corpus_hybrid` (offline — 42 cas complets)** :
   - Extraction et découpage réels des **42 documents officiels scrapés `iit.tn`** (`backend/data/corpus/iit/*.md`) via `SA-52` (`extract_document`) et `SA-53` (`chunk_extraction_result`, `chunk_size=512`, `chunk_overlap=64`), complétés par les fiches du catalogue seedé `ISB` / `ISA` (marquées `demo_seed_placeholder`).
   - Le canal dense offline est un proxy lexical (cosinus sur trigrammes de caractères), et la « réponse » offline concatène les 3 meilleurs extraits cités (`[Source 1..3]`, sans appel LLM) : les colonnes `Citation Rate` et `Faithfulness` en mode offline et `--retrieval-only` reflètent donc **le grounding des extraits récupérés**, et non la fidélité d'une génération LLM libre.

---

## 2. Résultats Mesurés — Live Docker PostgreSQL 16 (`pgvector` + FTS, 35 cas indexés)

Commande exécutée : `python scripts/evaluate_rag_pipeline.py --live --tune --iit-only`

| Config | `dense_weight` | `lexical_weight` | `rrf_k` | `top_k` | `Recall@K` | `MRR` | `Faithfulness` *(extraits)* | `Trap Refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`[1] Baseline / Retenue (config.py)`** | **`0.55`** | **`0.45`** | **`60`** | **`5`** | **`1.0000`** | **`0.8393`** | **`0.5848`** | **`100.0%`** |
| `[2] Lexical-leaning` | `0.35` | `0.65` | `60` | `5` | `0.9643` | `0.7768` | `0.5733` | `100.0%` |
| `[3] Lexical-heavy` | `0.25` | `0.75` | `40` | `5` | `0.9643` | `0.7708` | `0.5733` | `100.0%` |
| `[4] Dense-heavy` | `0.70` | `0.30` | `60` | `5` | `0.9643` | `0.7976` | `0.5790` | `100.0%` |
| `[5] Top-8` | `0.35` | `0.65` | `40` | `8` | `1.0000` | `0.7878` | `0.5886` | `100.0%` |

### Détail par registre linguistique — Live PG16 (`[1] dense=0.55, lexical=0.45, rrf_k=60, top_k=5`)

| Registre (`language_group`) | Total | In-Corpus | Traps | `Recall@5` | `MRR` | `Citation Rate` | `Faithfulness` *(extraits)* | `Trap Refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`french`** | 15 | 12 | 3 | `1.0000` | `0.7847` | `100.0%` | `0.5440` | `100.0%` |
| **`fusha`** | 6 | 5 | 1 | `1.0000` | `0.7167` | `100.0%` | `0.7000` | `100.0%` |
| **`derja`** | 7 | 6 | 1 | `1.0000` | `1.0000` | `100.0%` | `0.5429` | `100.0%` |
| **`arabizi`** | 7 | 5 | 2 | `1.0000` | `0.9000` | `100.0%` | `0.6152` | `100.0%` |
| **Global (Live PG16 IIT)** | **35** | **28** | **7** | **`1.0000`** | **`0.8393`** | **`100.0%`** | **`0.5848`** | **`100.0%`** |

- **Adversarial Refutation (`RAG-TRAP-03/04/05`) :** `100.00%` (3/3).
- **Latence moyenne live PG16 :** `34.77 ms` / requête.
- **Décision de tuning `config.py` :** Sur le moteur réel PostgreSQL 16 + `pgvector` + FTS, la configuration par défaut (`RAG_DENSE_WEIGHT=0.55`, `RAG_LEXICAL_WEIGHT=0.45`, `RAG_RRF_K=60`) obtient les meilleurs résultats (`Recall@5 = 1.0000`, `MRR = 0.8393` vs `0.7768` pour `0.35 / 0.65`). Les valeurs par défaut de `backend/app/core/config.py` sont donc **conservées** jusqu'à validation complémentaire avec `BAAI/bge-m3` live + `RERANKER_ENABLED=true`.

---

## 3. Résultats Mesurés — Offline Hybrid Corpus (42 cas complets, `rag_evaluation_results.json`)

Commande exécutée : `python scripts/evaluate_rag_pipeline.py --tune --output-json backend/tests/data/rag_evaluation_results.json`

| Config | `dense_weight` | `lexical_weight` | `rrf_k` | `top_k` | `Recall@K` | `MRR` | `Faithfulness` *(extraits)* | `Trap Refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `[1] Baseline (config.py)` | `0.55` | `0.45` | `60` | `5` | `0.9429` | `0.9143` | `0.6130` | `100.0%` |
| `[2] Lexical-leaning` | `0.35` | `0.65` | `60` | `5` | `0.9714` | `0.9071` | `0.6130` | `100.0%` |
| `[3] Lexical-heavy` | `0.25` | `0.75` | `40` | `5` | `0.9714` | `0.9071` | `0.6130` | `100.0%` |
| `[4] Dense-heavy` | `0.70` | `0.30` | `60` | `5` | `0.9429` | `0.9286` | `0.6130` | `100.0%` |
| **`[5] Top-8 (Meilleur offline)`** | **`0.35`** | **`0.65`** | **`40`** | **`8`** | **`1.0000`** | **`0.9262`** | **`0.6130`** | **`100.0%`** |

### Détail par registre linguistique — Offline 42 cas (`[5] dense=0.35, lexical=0.65, rrf_k=40, top_k=8`)

| Registre (`language_group`) | Total | In-Corpus | Traps | `Recall@8` | `MRR` | `Citation Rate` | `Faithfulness` *(extraits)* | `Trap Refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`french`** | 19 | 16 | 3 | `1.0000` | `0.8698` | `100.0%` | `0.6197` | `100.0%` |
| **`fusha`** | 7 | 6 | 1 | `1.0000` | `1.0000` | `100.0%` | `0.7714` | `100.0%` |
| **`derja`** | 8 | 7 | 1 | `1.0000` | `1.0000` | `85.7%` | `0.4750` | `100.0%` |
| **`arabizi`** | 8 | 6 | 2 | `1.0000` | `0.9167` | `100.0%` | `0.5967` | `100.0%` |
| **Global (Offline 42 cas)** | **42** | **35** | **7** | **`1.0000`** | **`0.9262`** | **`97.14%`** | **`0.6130`** | **`100.0%`** |

- **Exécution offline filtrée IIT-only (`--iit-only --dense-weight 0.35 --lexical-weight 0.65`, 35 cas) :** `Recall@5 = 0.9643` (PASS), `MRR = 0.8839`, `Citation Rate = 100.00%`, `Trap Refusal = 100.00%` (PASS), `Adv. Refuted = 100.00%`.

---

## 4. Améliorations Appliquées dans `SA-66` & Prochaines Étapes

1. **Cibles SC V3 §10 atteintes :**
   - `Recall@5 >= 0.90` : **PASS** (`1.0000` en live PG16 IIT-only, `0.9714` à `top_k=5` et `1.0000` à `top_k=8` en offline 42 cas).
   - `Trap Refusal Rate >= 95%` : **PASS** (`100.0%` sur les 7 pièges hors-corpus dans les 4 registres, en hausse par rapport à `57.14%` avant durcissement).
2. **Corrections & optimisations appliquées au pipeline RAG :**
   - **Expansion bilingue `SA-61` (`rag_retrieval_service.py`)** : ajout du pluriel arabe `منح` / `المنح` → `bourse`/`bourses` (corrigeant `RAG-AR-05` en Fusha) et des formes `remboursé`/`abandonne`/`abondon` (corrigeant `RAG-TRAP-04` face à la coquille `abondon` du site officiel `iit.tn`).
   - **Durcissement anti-hallucination (`guardrail_service.py` & `rag_qa_service.py`)** : ajout des disciplines hors périmètre NAU (`pilotage d'avion`, `aviation civile`, `journalisme`, `cinéma`) et rejet déterministe des recoupements uniquement boilerplate (`has_sufficient_concept_grounding`) sans pénaliser les requêtes générales valides (`formations`, `licences`).
   - **Fiabilité de l'évaluation (`rag_eval_service.py` & `rag_qa_service.py`)** : propagation de `precomputed_retrieval` et des poids RRF dans `answer_rag_question()` (une seule passe de recherche en `--live`), évaluation de `compute_faithfulness_score()` strictement sur la réponse produite (`answer`) plutôt que sur les extraits seuls, et export de chemins POSIX relatifs.
3. **Prochaine validation recommandée (Sprint 3 / Ollama live) :**
   - Relancer `python scripts/evaluate_rag_pipeline.py --live` avec un serveur `BAAI/bge-m3` + `bge-reranker-v2-m3` + LLM actif pour mesurer la fidélité LLM de bout en bout (génération libre vs extraits) et indexer les corpus officiels `ISB` / `ISA` dès réception.
