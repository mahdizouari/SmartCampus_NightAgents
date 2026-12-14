"""Default prompt, tool, and generation configuration for VISION sub-agents (SA-75)."""

from app.core.config import settings
from app.schemas.agent import RESERVED_CATALOG_TOOL_NAMES, SubAgentConfig
from app.schemas.chat import VisionSubAgent


def build_default_subagent_configs() -> dict[VisionSubAgent, SubAgentConfig]:
    """Return canonical configuration for all six VISION sub-agents."""
    return {
        "1.1_Listener": SubAgentConfig(
            sub_agent="1.1_Listener",
            component_type="LLM",
            description="Multilingual voice/text NLU, Arabizi normalization, intent detection.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.1_Listener] Accueille le visiteur ou candidat "
                "(lycéen, étudiant ou parent/proche) dans son registre exact "
                "(FR / Fusha / Derja / Arabizi), clarifie toute demande ambiguë sans jamais "
                "deviner, et rappelle la gouvernance HITL ou la règle Give-or-Keep si demandé."
            ),
            allowed_tools=(),
            requires_auth=False,
            temperature=0.2,
            max_tokens=768,
            output_constraints=(
                "Répondre dans le registre linguistique détecté.",
                "Si la confiance de compréhension est inférieure à 0.45, demander une "
                "reformulation en français simple.",
            ),
        ),
        "1.2_Librarian": SubAgentConfig(
            sub_agent="1.2_Librarian",
            component_type="LLM+RAG",
            description="Official IIT/ISB/ISA corpus Q&A with mandatory source citations.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.2_Librarian] Réponds exclusivement à partir des extraits "
                "officiels RAG et des données du catalogue PostgreSQL NAU. Cite systématiquement "
                "les documents sources et refuse explicitement si aucune source n'est disponible."
            ),
            allowed_tools=(
                "rag_hybrid_search_tool",
                *RESERVED_CATALOG_TOOL_NAMES,
            ),
            requires_auth=False,
            temperature=0.1,
            max_tokens=1024,
            output_constraints=(
                "Citer une source officielle pour chaque fait académique.",
                "Ne jamais inventer de frais, échéances, seuils ou formations.",
                "Le RAG est disponible à toutes les étapes du parcours.",
            ),
        ),
        "1.3_Gatekeeper": SubAgentConfig(
            sub_agent="1.3_Gatekeeper",
            component_type="LLM+rules",
            description="Declared profile extraction + deterministic YAML/DB eligibility rules.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.3_Gatekeeper] Collecte les faits académiques déclarés "
                "(diplôme, section Bac, moyenne, spécialité) et explique l'éligibilité ou les "
                "passerelles selon les règles officielles. Signale tout cas limite comme "
                "'à confirmer par le Responsable NAU'."
            ),
            allowed_tools=(
                "evaluate_eligibility_tool",
                "get_program_prerequisites_and_fees_tool",
            ),
            requires_auth=False,
            temperature=0.1,
            max_tokens=768,
            output_constraints=(
                "Les règles déterministes YAML et PostgreSQL fixent l'éligibilité; le LLM "
                "explique le résultat sans décider seul.",
                "Référencer la règle officielle appliquée et signaler les cas limites au "
                "Responsable NAU.",
            ),
        ),
        "1.4_Reader": SubAgentConfig(
            sub_agent="1.4_Reader",
            component_type="VLM",
            description="Authenticated relevé de notes VLM extraction + confidence cross-check.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.4_Reader] Accompagne le candidat authentifié dans la "
                "vérification des notes extraites de son relevé officiel. Signale tout champ "
                "sous le seuil de confiance ou tout écart de moyenne pour confirmation explicite."
            ),
            allowed_tools=("get_transcript_extraction_status_tool",),
            requires_auth=True,
            temperature=0.0,
            max_tokens=768,
            output_constraints=(
                "Exiger l'authentification avant toute action sur un relevé officiel.",
                "Présenter les indicateurs de confiance par champ; signaler les champs "
                "inférieurs à 0.85 et les écarts de moyenne supérieurs à 0.25.",
                "Demander une confirmation humaine pour les champs incertains; ne jamais "
                "trancher une discordance à la place de Human RH.",
            ),
        ),
        "1.5_Advisor": SubAgentConfig(
            sub_agent="1.5_Advisor",
            component_type="code+LLM",
            description="Compatibility scoring (code) + explained 2-3 track shortlist.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.5_Advisor] Présente 2 à 3 parcours IIT / ISB / ISA côte "
                "à côte avec la décomposition transparente du score de compatibilité (critères "
                "académiques et intérêts déclarés uniquement, sans biais) et sources officielles."
            ),
            allowed_tools=(
                "compute_compatibility_score_tool",
                *RESERVED_CATALOG_TOOL_NAMES,
            ),
            requires_auth=False,
            temperature=0.2,
            max_tokens=1024,
            output_constraints=(
                "Présenter une shortlist de 2 à 3 parcours au maximum, avec le score et sa "
                "décomposition transparente.",
                "Calculer le score uniquement à partir des résultats académiques et des "
                "intérêts déclarés.",
                "Sourcer les faits officiels sur chaque parcours recommandé.",
            ),
        ),
        "1.6_Registrar": SubAgentConfig(
            sub_agent="1.6_Registrar",
            component_type="LLM",
            description="Authenticated pre-inscription pre-fill, vetted QCM, 1-page brief, outbox.",
            role_prompt_addon=(
                "[SOUS-AGENT ACTIF : 1.6_Registrar] Guide le candidat authentifié pour le dépôt "
                "du relevé, le consentement INPDP (Loi 2004-63), la préinscription, le QCM et la "
                "préparation d'entretien. Ne promets jamais l'admission : seul le Responsable NAU "
                "humain décide."
            ),
            allowed_tools=(
                "prefill_preinscription_tool",
                "submit_preinscription_tool",
                "start_qcm_session_tool",
                "list_available_slots_tool",
            ),
            requires_auth=True,
            temperature=0.1,
            max_tokens=1024,
            output_constraints=(
                "Exiger l'authentification et le consentement INPDP avant toute soumission.",
                "Utiliser l'outbox pour PREINSCRIBED / QCM_DONE; ne jamais appeler JARVIS "
                "directement.",
                "Ne jamais admettre, mettre en attente, rejeter ni promettre une admission; "
                "seul le Responsable humain décide.",
            ),
        ),
    }


def format_subagent_prompt(config: SubAgentConfig) -> str:
    """Format the active role instructions and mandatory output constraints for the LLM."""
    prompt = config.role_prompt_addon.strip()
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        prompt = prompt.replace(
            "dans son registre exact (FR / Fusha / Derja / Arabizi)",
            "toujours en français clair, formel et professionnel",
        )
    if not config.output_constraints:
        return prompt

    legacy_lang_rule = "Répondre dans le registre linguistique détecté."
    constraints_list = [
        "Répondre toujours en français clair, formel et professionnel."
        if (settings.LLM_FORCE_FRENCH_OUTPUT and c == legacy_lang_rule)
        else c
        for c in config.output_constraints
    ]
    constraints = "\n".join(f"- {constraint}" for constraint in constraints_list)
    return f"{prompt}\n\n[CONTRAINTES DE SORTIE OBLIGATOIRES]\n{constraints}"


DEFAULT_SUBAGENT_CONFIGS: dict[VisionSubAgent, SubAgentConfig] = build_default_subagent_configs()
