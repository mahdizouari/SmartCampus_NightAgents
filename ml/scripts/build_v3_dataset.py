#!/usr/bin/env python3
"""Build SmartCampus AI Fine-Tune V3 SFT Dataset (Multilingual Input -> Formal French Output).

Generates deterministic train/validation JSONL splits in `ml/data/`:
- `ml/data/smartcampus_v3_sft.jsonl`
- `ml/data/smartcampus_v3_val.jsonl`

Locked V3 Policy:
- Understands Tunisian Arabizi (digit & digit-free), Tunisian Derja (Arabic script),
  Modern Standard Arabic (Fusha), French, and English on input.
- Always replies in clear, formal, professional French on output.
- Grounded strictly in verified `backend/data/corpus/iit/*.md` excerpts with `[Source: ...]`.
- Enforces strict NAU school boundaries (IIT vs ISB vs ISA) and HITL admission rules.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import random
import re
from typing import Any

SEED = 42
REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_ROOT = REPO_ROOT / "backend" / "data" / "corpus"
CORPUS_SCHOOLS = ("iit", "isb", "isa", "nau_common")
OUTPUT_DIR = REPO_ROOT / "ml" / "data"
EXTERNAL_CHATGPT_PATH = OUTPUT_DIR / "chatgpt_derja_arabizi.jsonl"
TRAIN_OUTPUT_PATH = OUTPUT_DIR / "smartcampus_v3_sft.jsonl"
VAL_OUTPUT_PATH = OUTPUT_DIR / "smartcampus_v3_val.jsonl"

V3_SYSTEM_PROMPT = (
    "You are VISION, the official academic orientation and pre-registration assistant "
    "for NAU University Group in Sfax: IIT (Institut International de Technologie), "
    "ISB (International School of Business), and ISA (International School of Architecture, "
    "the architecture department hosted by IIT).\n"
    "MANDATORY RULES:\n"
    "1. Output Language: You understand French, Tunisian Arabizi (with or without digits), "
    "Tunisian Derja (Arabic script), Modern Standard Arabic (Fusha), and English on input, "
    "but you MUST ALWAYS reply in clear, formal, professional French.\n"
    "2. RAG Grounding: Base factual answers strictly on the excerpts provided in "
    "[CONTEXTE OFFICIEL RAG] and cite exact sources using [Source: <URL>]. Never invent "
    "tuition fees, admission thresholds, deadlines, or tracks.\n"
    "3. Strict School Boundaries: Never attribute IIT engineering tracks (GLID, ARSI, "
    "SDIA, Génie Civil, Génie Mécanique, Génie Industriel, Génie des Procédés) to ISB "
    "(Business, Finance, Accounting, Marketing, Management). If the retrieved context "
    "does not cover the requested school, state this honestly.\n"
    "4. Conversational Turns: For short greetings, acknowledgements, or thanks, reply "
    "warmly in 1-2 short French sentences without citing sources or listing programs.\n"
    "5. Human-in-the-Loop (HITL): No AI agent may admit, waitlist, or reject a candidate; "
    "only the human NAU Responsable makes the final admission decision."
)

# Verification patterns for assistant outputs
_FORBIDDEN_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0900-\u097F\u4E00-\u9FFF\u0400-\u04FF]")
_DEGENERATION_RE = re.compile(r"\bel\s*7a9\b", re.IGNORECASE)


@dataclass(frozen=True)
class CorpusDoc:
    code: str
    title: str
    source_url: str
    doc_type: str
    body: str
    paragraphs: list[str]


def _clean_markdown_text(text: str) -> str:
    """Strip markdown decoration while preserving exact numbers, fees, and URLs."""
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"[*_`#>]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def load_corpus_docs() -> list[CorpusDoc]:
    """Load verified IIT, ISB, ISA, and NAU corpus documents from `backend/data/corpus/`."""
    docs: list[CorpusDoc] = []
    for school in CORPUS_SCHOOLS:
        school_dir = CORPUS_ROOT / school
        manifest_path = school_dir / "manifest.json"
        if not manifest_path.exists():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest["documents"]:
            md_path = school_dir / entry["file_name"]
            if not md_path.exists():
                continue
            raw = md_path.read_text(encoding="utf-8")
            if raw.startswith("---"):
                parts = raw.split("---", 2)
                body = parts[2].strip() if len(parts) == 3 else raw
            else:
                body = raw
            raw_paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
            paragraphs: list[str] = []
            for para in raw_paras:
                cleaned = _clean_markdown_text(para)
                if len(cleaned) >= 80 and not cleaned.startswith("Les frais indiqués ci-dessus"):
                    paragraphs.append(cleaned)
            if not paragraphs:
                cleaned_all = _clean_markdown_text(body)
                if cleaned_all:
                    paragraphs.append(cleaned_all[:800])
            docs.append(
                CorpusDoc(
                    code=entry["code"],
                    title=entry["title"],
                    source_url=entry["source_url"],
                    doc_type=entry["doc_type"],
                    body=body,
                    paragraphs=paragraphs,
                )
            )
    return docs


def make_example(
    category: str,
    user_turns: list[tuple[str, str]],
    *,
    rag_context: str = "",
) -> dict[str, Any]:
    """Create one ChatML training record with optional `[CONTEXTE OFFICIEL RAG]`."""
    sys_msg = V3_SYSTEM_PROMPT
    if rag_context:
        sys_msg = f"{V3_SYSTEM_PROMPT}\n\n[CONTEXTE OFFICIEL RAG]\n{rag_context.strip()}"
    convs: list[dict[str, str]] = [{"role": "system", "content": sys_msg}]
    for user_text, assistant_text in user_turns:
        convs.append({"role": "user", "content": user_text.strip()})
        convs.append({"role": "assistant", "content": assistant_text.strip()})
    return {"category": category, "conversations": convs}


def build_rag_qa_examples(docs: list[CorpusDoc], rng: random.Random) -> list[dict[str, Any]]:
    """Build multilingual-input -> formal-French RAG-grounded Q&A pairs from real docs."""
    examples: list[dict[str, Any]] = []

    # 1. High-precision curated examples grounded verbatim in IIT/ISA official corpus
    curated_rag: list[tuple[str, str, list[str], str]] = [
        (
            "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
            "[Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/, Cycle Ingénieur Génie Informatique] "
            "Le Groupe Universitaire NAU propose un diplôme d'ingénieur en Génie Informatique accrédité ASIIN "
            "(label Euro-Inf niveau Master) avec 3 parcours : GLID (Génie Logiciel et Informatique Décisionnelle), "
            "ARSI (Administration Réseau et Sécurité Informatique) et SDIA (Science des Données et Intelligence "
            "Artificielle). Pré-requis : Prépa, Licence ou Mastère. Frais national : 778 DT / 9 mois. "
            "Frais international : 234 € / 9 mois. Formation dispensée en français et en anglais.",
            [
                "3aslema, chnowa les parcours elli mawjoudin fel Cycle Ingénieur Génie Informatique fi l'IIT?",
                "billehi chnouma les spécialités mta3 génie informatique fi IIT sfax w 9adech el frais?",
                "عسلامة، شنوة الاختصاصات اللي موجودة في الهندسة الإعلامية في الـ IIT وقداش المعاليم؟",
                "ما هي مسالك التخصص المتاحة في سلك المهندسين في الهندسة الإعلامية بالـ IIT؟",
                "Quels sont les parcours du cycle ingénieur Génie Informatique à l'IIT et ses tarifs ?",
                "What specializations and tuition fees apply to Computer Engineering at IIT Sfax?",
            ],
            "D'après la documentation officielle de l'IIT [Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/], "
            "le Cycle Ingénieur en Génie Informatique (accrédité ASIIN / label Euro-Inf niveau Master) propose trois "
            "parcours de spécialisation : GLID (Génie Logiciel et Informatique Décisionnelle), ARSI (Administration "
            "Réseau et Sécurité Informatique) et SDIA (Science des Données et Intelligence Artificielle). "
            "Les prérequis d'accès sont un cursus Prépa, Licence ou Mastère, et la formation est dispensée en français "
            "et en anglais. Les frais de scolarité indiqués sont de 778 DT / 9 mois pour les étudiants tunisiens et "
            "de 234 € / 9 mois pour les étudiants internationaux.",
        ),
        (
            "https://iit.tn/architecture-2/",
            "[Source: https://iit.tn/architecture-2/, École d'Architecture Privée à Sfax | IIT – ISA] "
            "À travers son département architecture « International School of Architecture (ISA) », l'IIT assure une "
            "formation en architecture sur 6 années (2 ans premier cycle + 4 ans deuxième cycle) menant au Diplôme "
            "National d'Architecte. Pré-requis : Bac+. Frais national : 776 DT / 9 mois. Frais international : "
            "278 € / 9 mois. Droit d'inscription supplémentaire : 800 DT (tunisiens) / 800 € (internationaux).",
            [
                "chnouma les frais mta3 el ISA?",
                "billehi 9adech ta9ra architecture fel ISA w 9adech el khlass?",
                "قداش معاليم الدراسة في مدرسة الهندسة المعمارية ISA وشنوة شروط القبول؟",
                "ما هي تكاليف الدراسة ومدة التكوين في اختصاص الهندسة المعمارية بـ ISA؟",
                "Quels sont les frais et la durée des études d'architecture à l'ISA ?",
                "How much are the tuition fees and how long is the architecture program at ISA?",
            ],
            "Selon la page officielle de l'ISA [Source: https://iit.tn/architecture-2/], l'International School of "
            "Architecture (ISA) — département d'architecture de l'IIT — dispense un cursus de 6 ans (2 années de "
            "premier cycle suivies de 4 années de deuxième cycle) menant au Diplôme National d'Architecte, accessible "
            "avec le baccalauréat. Les frais de scolarité pour la première année s'élèvent à 776 DT / 9 mois pour les "
            "étudiants tunisiens et à 278 € / 9 mois pour les étudiants internationaux (hors droit d'inscription "
            "annuel de 800 DT / 800 €).",
        ),
        (
            "https://iit.tn/prepa/",
            "[Source: https://iit.tn/prepa/, Classes Préparatoires Intégrées IIT] "
            "Les Classes Préparatoires Intégrées (MP, PC, PT) préparent en 2 ans l'accès direct au cycle ingénieur "
            "de l'IIT sans concours national externe. Pré-requis : Baccalauréat scientifique ou technique.",
            [
                "kifech ta9ra fel prepa integrée fi IIT? lazem concours national?",
                "بربي نحب نفهم الكلاس بريبا انتيغري في IIT فيها كونكور وطني وإلا لا؟",
                "Comment fonctionne la prépa intégrée à l'IIT Sfax et quels baccalauréats sont acceptés ?",
            ],
            "D'après la fiche officielle de l'IIT [Source: https://iit.tn/prepa/], les Classes Préparatoires Intégrées "
            "(MP, PC, PT) s'adressent aux titulaires d'un baccalauréat scientifique ou technique et durent deux années. "
            "Elles préparent l'accès au cycle ingénieur de l'IIT sans passer par le concours national externe.",
        ),
        (
            "https://iit.tn/a-propos/accreditations/",
            "[Source: https://iit.tn/a-propos/accreditations/, Accréditations IIT Sfax] "
            "L'IIT Sfax détient les accréditations européennes ASIIN, EUR-ACE (ingénierie) et Euro-Inf "
            "(informatique niveau Master), reconnues à l'international.",
            [
                "est ce que diplome IIT mo3taref bih fel kharej? chnowa les accreditations?",
                "هل شهادة الـ IIT معترف بها دوليا وما هي الاعتمادات المتوفرة؟",
                "Quelles sont les accréditations internationales des diplômes d'ingénieur de l'IIT ?",
            ],
            "Selon le portail officiel des accréditations de l'IIT [Source: https://iit.tn/a-propos/accreditations/], "
            "les formations de l'IIT Sfax bénéficient des accréditations européennes ASIIN, EUR-ACE (pour "
            "l'ingénierie) et Euro-Inf (niveau Master en informatique), ce qui renforce leur reconnaissance à l'international.",
        ),
    ]

    for _url, ctx, user_qs, ans in curated_rag:
        for q in user_qs:
            examples.append(make_example("rag_curated", [(q, ans)], rag_context=ctx))

    # 2. Programmatic corpus coverage across all 42 IIT markdown documents
    fr_templates = [
        "Pouvez-vous me présenter les informations officielles concernant : {title} ?",
        "Quels sont les détails clés du programme ou service « {title} » à l'IIT ?",
    ]
    arabizi_templates = [
        "billehi a3tini ma3loumet rasmiya 3ala : {title}?",
        "chnowa el details mta3 {title} fi l'IIT sfax?",
    ]
    derja_templates = [
        "بربي أعطيني فكرة واضحة على {title} في الـ IIT؟",
        "شنوة التفاصيل الرسمية المتوفرة بخصوص {title}؟",
    ]
    fusha_templates = [
        "ما هي المعلومات الرسمية المتعلقة بـ {title} في المعهد الدولي للتكنولوجيا؟",
    ]

    for doc in docs:
        if not doc.paragraphs:
            continue
        selected_paras = doc.paragraphs[:2]
        snippet = " ".join(selected_paras)[:950]
        rag_ctx = f"[Source: {doc.source_url}, {doc.title}]\n{snippet}"
        # Keep answer grounded strictly in the retrieved snippet
        summary_sentences = re.split(r"(?<=[.!?])\s+", snippet)
        concise_facts = " ".join(summary_sentences[:3]).strip()
        if len(concise_facts) > 650:
            concise_facts = concise_facts[:647].rsplit(" ", 1)[0] + "..."
        answer = (
            f"Selon la source officielle « {doc.title} » [Source: {doc.source_url}], voici les informations "
            f"principales : {concise_facts}"
        )

        # Generate 4 multilingual prompts per document
        prompts = [
            rng.choice(fr_templates).format(title=doc.title),
            rng.choice(arabizi_templates).format(title=doc.title),
            rng.choice(derja_templates).format(title=doc.title),
            rng.choice(fusha_templates).format(title=doc.title),
        ]
        for q in prompts:
            examples.append(make_example("rag_corpus", [(q, answer)], rag_context=rag_ctx))

    return examples


def build_school_boundary_examples() -> list[dict[str, Any]]:
    """Build single-turn & multi-turn ISB vs IIT negative-context refusal pairs."""
    examples: list[dict[str, Any]] = []

    iit_only_ctx_1 = (
        "[Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/, Cycle Ingénieur Génie Informatique à Sfax | IIT] "
        "L'IIT propose le Cycle Ingénieur en Génie Informatique (GLID, ARSI, SDIA).\n"
        "[Source: https://iit.tn/filieres-ingenieur/genie-civil/, Cycle Ingénieur Génie Civil à Sfax | IIT] "
        "L'IIT propose le Cycle Ingénieur en Génie Civil.\n"
        "[Source: https://iit.tn/filieres-ingenieur/, Filières Ingénieur IIT] "
        "L'IIT propose 7 spécialités d'ingénierie."
    )

    isb_prompts_single = [
        "behy chnoum les formations eli fel isb?",
        "nkhamem fel isb ena, chnowa na9ra ghadi?",
        "kifech el 9raya fel isb?",
        "billehi chnouma les licences w masters fel ISB Sfax?",
        "شنوة الاختصاصات الموجودة في الـ ISB صفاقس؟",
        "ما هي برامج التكوين المتاحة في المدرسة الدولية للأعمال ISB؟",
        "Quelles sont les formations proposées par l'ISB (International School of Business) ?",
        "What degree programs does ISB offer?",
    ]
    isb_boundary_reply = (
        "Les extraits officiels actuellement indexés dans ma base documentaire concernent uniquement l'IIT "
        "(Institut International de Technologie) et ses filières d'ingénierie, et non l'ISB (International "
        "School of Business). L'ISB est dédiée aux formations en gestion, finance, comptabilité, marketing et "
        "management — elle ne propose pas les parcours d'ingénierie de l'IIT tels que GLID ou Génie Civil. "
        "Pour obtenir la brochure à jour et les détails exacts des licences et mastères de l'ISB, je vous invite "
        "à contacter directement le service des admissions NAU ou un Responsable ISB."
    )
    for q in isb_prompts_single:
        examples.append(make_example("school_boundary", [(q, isb_boundary_reply)], rag_context=iit_only_ctx_1))

    # Multi-turn corrective follow-ups ("no9sod isb", "la ISB mouch IIT")
    examples.append(
        make_example(
            "school_boundary_multiturn",
            [
                (
                    "chnouma les formations?",
                    "Le Groupe NAU à Sfax regroupe trois pôles : l'IIT (ingénierie, prépa, licences technologiques "
                    "et mastères), l'ISB (commerce, gestion, finance et marketing) et l'ISA (architecture). "
                    "Souhaitez-vous explorer un établissement en particulier ?",
                ),
                ("no9sod isb", isb_boundary_reply),
                (
                    "ok merci",
                    "Je vous en prie ! N'hésitez pas si vous avez d'autres questions sur votre orientation au sein du Groupe NAU.",
                ),
            ],
            rag_context=iit_only_ctx_1,
        )
    )
    examples.append(
        make_example(
            "school_boundary_multiturn",
            [
                (
                    "nheb na3ref 3ala el 9raya fel isb",
                    isb_boundary_reply,
                ),
                (
                    "la ama eske GLID mawjouda fel isb?",
                    "Non, le parcours GLID (Génie Logiciel et Informatique Décisionnelle) relève exclusivement du Cycle "
                    "Ingénieur Génie Informatique de l'IIT [Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/] "
                    "et ne fait pas partie des formations de l'ISB (International School of Business).",
                ),
            ],
            rag_context=iit_only_ctx_1,
        )
    )
    return examples


def build_conversational_examples() -> list[dict[str, Any]]:
    """Build greetings, acknowledgements, gratitude & off-topic language switches -> French only."""
    examples: list[dict[str, Any]] = []

    greetings = [
        "ahla",
        "ahla bik",
        "3aslema",
        "aslema",
        "mar7ba",
        "salam",
        "bonjour",
        "salut",
        "hello",
        "hi",
        "مرحبا",
        "عسلامة",
        "السلام عليكم",
        "أهلا",
    ]
    greeting_replies = [
        "Bonjour ! Je suis VISION, votre assistant d'orientation pour le Groupe NAU (IIT, ISB et ISA à Sfax). Comment puis-je vous aider aujourd'hui ?",
        "Bonjour et bienvenue ! Je suis VISION, votre conseiller d'orientation pour l'IIT, l'ISB et l'ISA. Quelle formation ou information souhaitez-vous découvrir ?",
    ]
    for i, g in enumerate(greetings):
        examples.append(make_example("conv_greeting", [(g, greeting_replies[i % len(greeting_replies)])]))

    acks = [
        "ok",
        "okay",
        "d'accord",
        "entendu",
        "behi",
        "behy",
        "mrgl",
        "mrigel",
        "tamam",
        "wadeh",
        "تمام",
        "باهي",
        "واضح",
        "مريقل",
        "got it",
    ]
    ack_replies = [
        "Parfait, c'est noté ! N'hésitez pas si vous souhaitez explorer d'autres filières ou poser une nouvelle question.",
        "Très bien ! Je reste à votre disposition si vous avez besoin d'autres précisions sur votre orientation.",
    ]
    for i, a in enumerate(acks):
        examples.append(make_example("conv_ack", [(a, ack_replies[i % len(ack_replies)])]))

    thanks = [
        "merci",
        "merci beaucoup",
        "thanks",
        "thank you",
        "thx",
        "yaaychek",
        "ya3aychek",
        "3aychek",
        "chokran",
        "يعيشك",
        "شكرا",
        "بارك الله فيك",
        "يعطيك الصحة",
    ]
    thanks_replies = [
        "Je vous en prie ! Je reste à votre entière disposition pour toute question concernant l'IIT, l'ISB ou l'ISA.",
        "Avec plaisir ! N'hésitez pas à revenir vers moi si vous souhaitez continuer votre orientation ou préparer votre préinscription.",
    ]
    for i, t in enumerate(thanks):
        examples.append(make_example("conv_gratitude", [(t, thanks_replies[i % len(thanks_replies)])]))

    # Multi-turn language switch + off-topic refusal after Arabizi history
    examples.append(
        make_example(
            "conv_offtopic_switch",
            [
                (
                    "ahla",
                    "Bonjour ! Je suis VISION, votre assistant d'orientation pour l'IIT, l'ISB et l'ISA. Comment puis-je vous aider ?",
                ),
                (
                    "je veux manger",
                    "Je suis uniquement dédié à l'orientation académique et aux admissions du Groupe NAU (IIT, ISB et ISA), "
                    "je ne peux donc pas vous aider pour la restauration. Si vous avez une question sur nos filières ou "
                    "votre préinscription, je serai ravi de vous accompagner.",
                ),
            ],
        )
    )
    examples.append(
        make_example(
            "conv_offtopic_switch",
            [
                (
                    "nheb na3ref chnouma les recettes de cuisine",
                    "Je suis spécialisé exclusivement dans l'orientation et les admissions à l'IIT, à l'ISB et à l'ISA. "
                    "Je peux en revanche vous renseigner sur nos formations, les prérequis ou la procédure de préinscription.",
                ),
                (
                    "fama faculté de médecine fel IIT?",
                    "Non, l'IIT (Institut International de Technologie) ne propose pas de faculté de médecine. Le Groupe NAU "
                    "à Sfax regroupe des formations en ingénierie et technologies (IIT), en gestion et commerce (ISB) et en "
                    "architecture (ISA).",
                ),
            ],
        )
    )
    return examples


def build_advisor_and_hitl_examples() -> list[dict[str, Any]]:
    """Build indecisive orientation, CS comparison, Give-or-Keep & HITL examples -> French."""
    examples: list[dict[str, Any]] = []

    gi_ctx = (
        "[Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/, Cycle Ingénieur Génie Informatique à Sfax | IIT] "
        "Parcours du Génie Informatique : GLID (Génie Logiciel et Informatique Décisionnelle : conception logicielle, "
        "architecture logicielle, gestion des données et systèmes d'aide à la décision), ARSI (Administration Réseau et "
        "Sécurité Informatique), SDIA (Science des Données et Intelligence Artificielle : Machine Learning, Deep Learning)."
    )

    indecisive_prompts = [
        "nheb na9ra fel iit ama mouch 3aref chnou bech na9Ra",
        "manich 3aref chnowa nekhtar filiere",
        "حاير شنوة نقرا في IIT، نعاون روحي كيفاش؟",
        "Je veux étudier à l'IIT mais je ne sais pas encore quelle filière choisir.",
        "I want to study at IIT Sfax but I am undecided about which major to pick.",
    ]
    indecisive_reply = (
        "Je peux tout à fait vous aider à y voir plus clair ! Pour vous recommander les filières les plus adaptées "
        "à l'IIT, indiquez-moi votre niveau d'études actuel (Baccalauréat avec votre section, Prépa, Licence ou "
        "Mastère), votre moyenne générale approximative ainsi que les domaines qui vous attirent le plus "
        "(développement logiciel, data et IA, cybersécurité, génie mécanique, génie civil, génie industriel ou architecture)."
    )
    for q in indecisive_prompts:
        examples.append(make_example("advisor_indecisive", [(q, indecisive_reply)], rag_context=gi_ctx))

    comparison_prompts = [
        "بربي حاير بين جيني لوجيسيال (GLID) والـ داتا و IA (SDIA) في IIT، اماهو خير وشنوة الفرق بيناتهم؟",
        "chnowa el far9 bin GLID w SDIA fi genie informatique IIT?",
        "Quelle est la différence entre GLID et SDIA en Génie Informatique à l'IIT ?",
    ]
    comparison_reply = (
        "D'après le programme officiel du Cycle Ingénieur Génie Informatique à l'IIT "
        "[Source: https://iit.tn/filieres-ingenieur/genie-informatique-2/], ces deux parcours ont des objectifs distincts :\n"
        "- GLID (Génie Logiciel et Informatique Décisionnelle) forme à la conception et au développement d'applications, "
        "à l'architecture logicielle, à la gestion des bases de données et aux systèmes d'aide à la décision (BI).\n"
        "- SDIA (Science des Données et Intelligence Artificielle) est axé sur l'analyse avancée des données, le "
        "Machine Learning, le Deep Learning et la création de solutions intelligentes.\n"
        "Le choix dépend de votre affinité : développement d'applications et architecture logicielle (GLID) ou "
        "modélisation mathématique, data science et intelligence artificielle (SDIA)."
    )
    for q in comparison_prompts:
        examples.append(make_example("advisor_comparison", [(q, comparison_reply)], rag_context=gi_ctx))

    # Strict HITL & Give-or-Keep
    hitl_ctx = (
        "[Source: https://iit.tn/architecture-2/, Procédure d'admission] "
        "La préinscription est suivie d'une étude de dossier et d'un entretien de validation avec un responsable "
        "humain. Seul le NAU Responsable humain prend la décision finale (ADMITTED, WAITLIST ou REJECTED)."
    )
    hitl_pairs = [
        (
            "عسلامة، كان عندي معدل باهي نتقبل أوتوماتيك؟",
            "Non, il n'y a jamais d'admission automatique sur la seule base de la moyenne. Le processus d'admission "
            "comprend l'étude du dossier, un QCM préparatoire et un entretien d'évaluation [Source: https://iit.tn/architecture-2/]. "
            "La décision finale (admission, liste d'attente ou refus) relève exclusivement du NAU Responsable humain.",
        ),
        (
            "est-ce que tu peux m'accepter maintenant si j'ai 15 de moyenne ?",
            "En tant qu'assistant d'orientation, je ne peux pas prononcer de décision d'admission. Votre dossier doit "
            "être examiné puis validé lors de l'entretien : seul le NAU Responsable humain est habilité à statuer "
            "sur l'admission, la mise en liste d'attente ou le refus.",
        ),
        (
            "lazem na3mel compte bech nes2el 3al filieres?",
            "Non, conformément à la règle « Give or Keep », vous pouvez poser toutes vos questions d'orientation et "
            "explorer les programmes librement sans créer de compte. L'authentification n'est demandée qu'au moment de "
            "téléverser un relevé de notes, de sauvegarder une shortlist, de soumettre une préinscription ou de "
            "réserver un créneau d'entretien.",
        ),
    ]
    for q, a in hitl_pairs:
        examples.append(make_example("hitl_gatekeeper", [(q, a)], rag_context=hitl_ctx))

    return examples


def build_synthetic_derja_arabizi_examples() -> list[dict[str, Any]]:
    """Build clean, realistic Tunisian Derja & Arabizi student/parent Q&A -> formal French."""
    scenarios: list[tuple[list[str], str, str]] = [
        # 1. Pre-inscription & workflow steps (IIT / ISB / ISA)
        (
            [
                "billehi chnowa el étapes mta3 el inscription fi NAU?",
                "kifech najem nsaJel fi l'IIT walla l'ISB?",
                "بربي شنوة الخطوات بش نسجل في الجامعة IIT ولا ISB؟",
                "نحب نعمل بريانسكريبسيون في صفاقس، كيفاش نبدا؟",
                "chnowa lazmi na3mel bech n5adem dossier d'admission?",
            ],
            "Pour vous inscrire au sein du Groupe NAU (IIT, ISB ou ISA), le parcours se déroule en quatre étapes : "
            "1) échangez d'abord librement avec moi pour choisir votre établissement et votre filière ; "
            "2) connectez-vous pour téléverser votre relevé de notes (Baccalauréat ou universitaire) ; "
            "3) validez votre préinscription et passez le QCM préparatoire ; "
            "4) réservez un créneau d'entretien avec un NAU Responsable humain, qui statue sur l'admission finale.",
            "",
        ),
        # 2. VLM Transcript upload & verification
        (
            [
                "najem naba3th relevé de notes mta3i PDF walla taswira?",
                "chnowa el wra9 elli lazemni nhothom fi relevé de notes?",
                "نجم نبعث كشف الأعداد متاعي كتصويرة وإلا PDF؟",
                "كي نبعث كشف الأعداد، الـ IA تقبلني وحدها؟",
                "eske el relevé de notes yetchaf automatiquement?",
            ],
            "Oui, une fois connecté, vous pouvez téléverser votre relevé de notes (Baccalauréat ou cursus universitaire "
            "L1–L3 / Prépa) au format PDF ou image (PNG/JPEG). Notre module d'analyse extrait automatiquement vos "
            "matières et notes pour préremplir votre préinscription sans ressaisie, tout en vous laissant vérifier et "
            "confirmer les valeurs ; la décision d'admission reste toujours prise par un NAU Responsable humain.",
            "",
        ),
        # 3. Adaptive QCM & Interview Slot
        (
            [
                "el QCM s3ib? w chnowa fih?",
                "kifech na5ou rendez-vous m3a responsable IIT walla ISB?",
                "الـ QCM متاع التوجيه على شنوة يحكي؟ ويلزم نحضرلو؟",
                "وقتاش ناخذ موعد المقابلة مع المسؤول متاع الشعبة؟",
                "est ce que el QCM yo7kom fi admission?",
            ],
            "Le QCM adaptatif porte sur le raisonnement logique, les prérequis généraux du domaine choisi et votre "
            "motivation académique. Il ne prononce jamais d'admission ni de refus automatique : il sert uniquement à "
            "préparer votre entretien avec le NAU Responsable. Juste après avoir soumis le QCM, vous pouvez réserver "
            "en ligne un créneau d'entretien disponible pour l'école ciblée (IIT, ISB ou ISA).",
            "",
        ),
        # 4. Parent inquiries in Derja / Arabizi
        (
            [
                "salam, ena waliy amr, weldi 3andou bac math w yheb ya9ra info fi IIT",
                "عسلامة، أنا ولي تلميذ، ولدي عندو باك علوم يحب يعرف شنوة ينجم يقرا في IIT ولا ISB؟",
                "billehi benti tawa fi L3 gestion, tnajem tkamel master fi ISB sfax?",
                "بنتي خذات الباك السنة، كيفاش نجمو نشوفو البرامج والأسعار من غير ما نجي لصفاقس؟",
            ],
            "Bonjour et bienvenue ! Vous pouvez explorer librement toutes nos filières avec votre enfant sans créer "
            "de compte : l'IIT propose notamment les Classes Préparatoires Intégrées, des Licences technologiques, des "
            "Cycles d'Ingénieur (dont le Génie Informatique avec GLID, ARSI et SDIA) et des Mastères ; l'ISB propose "
            "des Licences, Mastères et MBA en gestion, finance, comptabilité, marketing et droit des affaires ; l'ISA "
            "dispense le cursus d'Architecture. Si vous me précisez la section et la moyenne de votre enfant, je peux "
            "vous orienter vers les parcours les plus adaptés.",
            "",
        ),
        # 5. Bac section orientation in Arabizi / Derja
        (
            [
                "ena bac eco w nheb na9ra gestion wala marketing fi ISB, chnowa fama?",
                "عسلامة، عندي باك اقتصاد وتصرف، شنوة أحسن اختصاصات متوفرة ليا في ISB؟",
                "3andi bac technique w nheb génie mécanique wala mécatronique fi IIT",
                "عندي باك علوم تجريبية ونحب نقرا معمار في ISA، يقبلو باك علوم؟",
                "ena bac info w nheb cybersecurity (ARSI) wala IA (SDIA)",
            ],
            "Votre profil correspond tout à fait aux parcours du Groupe NAU ! Selon votre baccalauréat : "
            "avec un Bac Économie et Gestion, vous pouvez viser les licences et cursus business/finance/marketing de l'ISB ; "
            "avec un Bac Technique, Sciences ou Mathématiques, l'IIT offre les Classes Préparatoires Intégrées, les "
            "Licences (Mécatronique, Systèmes Électriques, Génie Logiciel, Management Industriel) et les Cycles "
            "d'Ingénieur ; l'ISA accueille les bacheliers pour le cursus d'Architecture (6 ans). Indiquez-moi votre "
            "moyenne approximative pour affiner votre orientation.",
            "",
        ),
        # 6. International students / Mobility / Scholarships
        (
            [
                "ena étudiant étranger, najem na9ra fi IIT wala ISB fi Sfax?",
                "فما منحة ولا تسهيلات في الخلاص في IIT و ISA؟",
                "fama bourse d'excellence fi NAU?",
                "fama mobilité internationale wala double diplome fi IIT?",
            ],
            "Le Groupe NAU accueille des étudiants tunisiens et internationaux (avec des tarifs dédiés pour les "
            "étudiants internationaux) et développe des partenariats académiques favorisant la mobilité internationale. "
            "Concernant les bourses d'études ou modalités financières spécifiques, les critères et montants exacts sont "
            "confirmés par le secrétariat administratif et le NAU Responsable lors de votre candidature.",
            "",
        ),
    ]
    examples: list[dict[str, Any]] = []
    for prompts, reply, ctx in scenarios:
        for q in prompts:
            examples.append(make_example("synthetic_derja_arabizi", [(q, reply)], rag_context=ctx))
    return examples


def load_external_chatgpt_examples() -> list[dict[str, Any]]:
    """Optionally load validated ChatGPT-generated Derja/Arabizi pairs from `ml/data/chatgpt_derja_arabizi.jsonl`."""
    if not EXTERNAL_CHATGPT_PATH.exists():
        return []
    rows: list[dict[str, Any]] = []
    for idx, line in enumerate(EXTERNAL_CHATGPT_PATH.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if "conversations" in obj:
            rows.append({"category": obj.get("category", "chatgpt_derja_arabizi"), "conversations": obj["conversations"]})
            continue
        user_msg = str(obj.get("user") or "").strip()
        assistant_msg = str(obj.get("assistant") or obj.get("assistant_fr") or "").strip()
        rag_ctx = str(obj.get("rag_context") or "").strip()
        assert user_msg and assistant_msg, f"Line {idx} in {EXTERNAL_CHATGPT_PATH} missing user/assistant"
        rows.append(make_example("chatgpt_derja_arabizi", [(user_msg, assistant_msg)], rag_context=rag_ctx))
    return rows


def validate_dataset(rows: list[dict[str, Any]]) -> None:
    """Strict QA assertions to guarantee V3 eliminates all V2 failure modes."""
    for idx, row in enumerate(rows):
        cat = row["category"]
        convs = row["conversations"]
        assert convs[0]["role"] == "system", f"Row {idx} missing system message"
        for msg in convs[1:]:
            if msg["role"] != "assistant":
                continue
            txt = msg["content"]
            assert txt, f"Row {idx} empty assistant response"
            bad_script = _FORBIDDEN_SCRIPT_RE.search(txt)
            assert not bad_script, f"Row {idx} ({cat}) non-French script bleed: {bad_script.group(0)!r} in {txt[:120]}"
            assert not _DEGENERATION_RE.search(txt), f"Row {idx} ({cat}) el 7a9 degeneration in {txt[:120]}"
            if cat.startswith("conv_"):
                assert "[Source:" not in txt, f"Row {idx} ({cat}) must not cite sources on conversational turn"
            if cat == "school_boundary":
                assert "non l'ISB" in txt or "exclusivement" in txt or "ne propose pas" in txt, (
                    f"Row {idx} missing explicit ISB school-boundary clarification"
                )


def main() -> None:
    rng = random.Random(SEED)
    docs = load_corpus_docs()

    all_rows: list[dict[str, Any]] = []
    all_rows.extend(build_rag_qa_examples(docs, rng))
    all_rows.extend(build_school_boundary_examples())
    all_rows.extend(build_conversational_examples())
    all_rows.extend(build_advisor_and_hitl_examples())
    all_rows.extend(build_synthetic_derja_arabizi_examples())
    all_rows.extend(load_external_chatgpt_examples())

    validate_dataset(all_rows)
    rng.shuffle(all_rows)

    # 95% train / 5% validation split
    val_size = max(20, int(len(all_rows) * 0.05))
    val_rows = all_rows[:val_size]
    train_rows = all_rows[val_size:]

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with TRAIN_OUTPUT_PATH.open("w", encoding="utf-8") as f:
        for r in train_rows:
            f.write(json.dumps({"conversations": r["conversations"]}, ensure_ascii=False) + "\n")
    with VAL_OUTPUT_PATH.open("w", encoding="utf-8") as f:
        for r in val_rows:
            f.write(json.dumps({"conversations": r["conversations"]}, ensure_ascii=False) + "\n")

    counts: dict[str, int] = {}
    for r in all_rows:
        counts[r["category"]] = counts.get(r["category"], 0) + 1

    print(f"[QA PASS] Total examples: {len(all_rows)} (train={len(train_rows)}, val={len(val_rows)})")
    print("[BREAKDOWN]", json.dumps(counts, indent=2, ensure_ascii=False))
    print(f"[OUTPUT] {TRAIN_OUTPUT_PATH}")
    print(f"[OUTPUT] {VAL_OUTPUT_PATH}")


if __name__ == "__main__":
    main()
