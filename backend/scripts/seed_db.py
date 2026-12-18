"""
SA-18 — Seed script: Alimenter la base avec des données de démonstration.

Données initiales conformes aux spécifications du campus NAU :
  - Établissements :
      * IIT : Institut International de Technologie
      * ISB : International School of Business
      * ISA : Institut Supérieur d'Architecture
  - Spécialités d'ingénierie IIT :
      * Génie Logiciel & Informatique Décisionnelle (GLID)
      * Administration Réseaux & Sécurité Informatique (ARSI)
      * Data Science & Intelligence Artificielle (DSIA)
      * Génie Mécanique, Génie Industriel, Génie Énergétique, Génie Civil
      * Classes Préparatoires Intégrées & Licence en Informatique
  - Formations Architecture ISA :
      * Diplôme du Premier Cycle d'Études en Architecture
      * Diplôme National d'Architecte (Deuxième Cycle)
      * Licence en Architecture d'Intérieur & Design d'Espace
  - Formations Gestion & Business ISB :
      * Licences Administration des Affaires, Finance, Marketing Digital
      * Master Management Stratégique & International
  - Grilles tarifaires 2026-2027 et échéanciers de paiement
  - Prérequis d'admission Gatekeeper (bac, prépa, licence, passerelle)
  - Comptes responsables de chaque filière (IIT, ISB, ISA), RH, Admin et Candidat
  - Candidat de test avec profil Bac et matières/notes déclarées
  - Créneaux d'entretien (slots) pour les responsables des 3 écoles

IDEMPOTENT : exécutable à volonté sans créer de doublons.

Usage :
    docker exec smartcampus_backend python scripts/seed_db.py
"""

import asyncio
import logging
import os
import sys
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# ---------------------------------------------------------------------------
# Configuration & Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("seed")

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://smartcampus_app:smartcampus_app_secret@localhost:5433/smartcampus_db",
)


# ---------------------------------------------------------------------------
# 1. Établissements — core.school
#    Codes contraints : 'iit', 'isb', 'isa'
# ---------------------------------------------------------------------------
SCHOOLS = [
    {
        "code": "iit",
        "name": "Institut International de Technologie",
        "is_extension": False,
    },
    {
        "code": "isb",
        "name": "International School of Business",
        "is_extension": False,
    },
    {
        "code": "isa",
        "name": "Institut Supérieur d'Architecture",
        "is_extension": True,
    },
]

# ---------------------------------------------------------------------------
# 2. Rôles — core.roles
#    Codes contraints : 'student', 'rh', 'responsable', 'direction', 'admin'
# ---------------------------------------------------------------------------
ROLES = [
    {
        "code": "admin",
        "label": "Administrateur Plateforme",
        "description": "Accès total à la plateforme SmartCampus AI.",
    },
    {
        "code": "responsable",
        "label": "Responsable de Filière",
        "description": "Responsable pédagogique d'une école (IIT, ISB ou ISA).",
    },
    {
        "code": "rh",
        "label": "Chargé RH / Admissions",
        "description": "Gère les dossiers de candidature et les entretiens.",
    },
    {
        "code": "direction",
        "label": "Direction NAU",
        "description": "Direction générale du groupe NAU — accès vue stratégique.",
    },
    {
        "code": "student",
        "label": "Candidat / Étudiant",
        "description": "Candidat en cours d'orientation, préinscription et admission.",
    },
]

# ---------------------------------------------------------------------------
# 3. Programmes — core.program
#    degree_level : 'licence', 'prepa', 'cycle_ingenieur', 'master'
# ---------------------------------------------------------------------------
PROGRAMS = [
    # ── IIT : Génie Informatique & Technologies ──────────────────────────────
    {
        "code": "IIT-ING-GLID",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Génie Logiciel & Informatique Décisionnelle",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Génie Logiciel & Informatique Décisionnelle (GLID)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Parcours GLID du diplôme d'ingénieur en Génie Informatique accrédité "
            "ASIIN (label Euro-Inf) : conception et développement logiciel, "
            "architecture applicative, gestion des données et informatique décisionnelle."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    {
        "code": "IIT-ING-ARSI",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Administration Réseaux & Sécurité Informatique",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Réseaux & Sécurité Informatique (ARSI)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Parcours ARSI du diplôme d'ingénieur en Génie Informatique accrédité "
            "ASIIN (label Euro-Inf) : ingénierie des réseaux, administration des "
            "systèmes, infrastructures Cloud et cybersécurité."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    {
        "code": "IIT-ING-DSIA",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Data Science & Intelligence Artificielle",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Data Science & Intelligence Artificielle (DSIA)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Parcours SDIA / DSIA du diplôme d'ingénieur en Génie Informatique "
            "accrédité ASIIN (label Euro-Inf) : science des données, apprentissage "
            "automatique (Machine Learning), Deep Learning et systèmes intelligents."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    # ── IIT : Autres Filières d'Ingénierie ────────────────────────────────────
    {
        "code": "IIT-ING-MECA",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Génie Mécanique",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Génie Mécanique",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation en conception mécanique assistée par ordinateur (CAO), "
            "mécatronique, robotique industrielle et fabrication avancée."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-mecanique-2/",
    },
    {
        "code": "IIT-ING-INDUS",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Génie Industriel",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Génie Industriel & Supply Chain",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation d'ingénieurs accréditée EUR-ACE (ASIIN) en optimisation "
            "des processus industriels, logistique, Supply Chain, lean manufacturing "
            "et industrie 4.0."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-industriel-2/",
    },
    {
        "code": "IIT-ING-ENER",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Génie Énergétique & Environnement",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Génie Énergétique",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Efficacité énergétique, énergies renouvelables (solaire, éolien), "
            "systèmes thermiques, transition écologique et bilans carbone."
        ),
        "source_document": "TODO(corpus): official_iit_energy_url_pending",
    },
    {
        "code": "IIT-ING-CIVIL",
        "school_code": "iit",
        "title": "Cycle Ingénieur — Génie Civil",
        "degree_level": "cycle_ingenieur",
        "degree_title": "Ingénieur en Génie Civil & Bâtiment",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Calcul des structures béton armé et métallique, géotechnique, "
            "conduite de chantiers de BTP, modélisation BIM et infrastructures."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-civil/",
    },
    # ── IIT : Cycle Préparatoire & Licence ────────────────────────────────────
    {
        "code": "IIT-PREPA",
        "school_code": "iit",
        "title": "Classes Préparatoires Intégrées",
        "degree_level": "prepa",
        "degree_title": "Cycle Préparatoire Scientifique et Technologique",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Deux années intensives en mathématiques, physique, chimie, STA et "
            "informatique préparant à l'intégration aux écoles d'ingénieurs IIT."
        ),
        "source_document": "https://iit.tn/prepa/",
    },
    {
        "code": "IIT-LIC-INFO",
        "school_code": "iit",
        "title": "Licence en Sciences de l'Informatique",
        "degree_level": "licence",
        "degree_title": "Licence en Sciences Informatiques",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL", "DISTANCIEL"],
        "description": (
            "Formation fondamentale en génie logiciel et systèmes intelligents, "
            "bases de données, réseaux, développement web/mobile et IA."
        ),
        "source_document": "https://iit.tn/genie-logiciel-systemes-intelligents/",
    },
    # ── ISB : Licences Nationales, LBA & Business Intelligence (24 programmes officiels) ──
    {
        "code": "ISB-LIC-BUSINESS",
        "school_code": "isb",
        "title": "Licence in Business Administration (LBA)",
        "degree_level": "licence",
        "degree_title": "Licence in Business Administration (LBA — Anglais)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Licence en Administration des Affaires dispensée en anglais (180 crédits) "
            "couvrant comptabilité, finance, marketing, systèmes d'information, gestion "
            "des risques, entrepreneuriat et e-business."
        ),
        "source_document": "https://isb.tn/program-lba/",
    },
    {
        "code": "ISB-LIC-BI",
        "school_code": "isb",
        "title": "Licence en Business Intelligence",
        "degree_level": "licence",
        "degree_title": "Licence en Business Intelligence (Bilingue)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Licence bilingue formant des spécialistes capables d'exploiter les données "
            "décisionnelles, les systèmes d'information de gestion et l'analyse business."
        ),
        "source_document": "https://isb.tn/business-intelligence/",
    },
    {
        "code": "ISB-LIC-MGMT",
        "school_code": "isb",
        "title": "Licence Nationale en Management",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion — Management",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation spécialisée en management conciliant fondements théoriques et "
            "études de cas réelles, simulation d'entreprise, stage et projet de fin d'études."
        ),
        "source_document": "https://isb.tn/management/",
    },
    {
        "code": "ISB-LIC-COMPTA",
        "school_code": "isb",
        "title": "Licence Nationale en Comptabilité",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion — Comptabilité",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Expertise en matière comptable, juridique, fiscale et financière pour la "
            "tenue, l'analyse et le contrôle des comptes des entreprises."
        ),
        "source_document": "https://isb.tn/comptabilite/",
    },
    {
        "code": "ISB-LIC-FINANCE",
        "school_code": "isb",
        "title": "Licence Nationale en Finance",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion — Finance",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation de cadres spécialisés en finance de marché, finance internationale, "
            "gestion des risques et évaluation de projets d'investissement."
        ),
        "source_document": "https://isb.tn/finance/",
    },
    {
        "code": "ISB-LIC-LOGISTIQUE",
        "school_code": "isb",
        "title": "Licence Nationale en Logistique et Production",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion — Logistique et Production",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Maîtrise de la chaîne logistique, de l'ordonnancement, de l'approvisionnement "
            "et de la gestion de production en entreprise."
        ),
        "source_document": "https://isb.tn/logistique-et-production/",
    },
    {
        "code": "ISB-LIC-MARKETING",
        "school_code": "isb",
        "title": "Licence Nationale en Marketing",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion — Marketing",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Préparation aux fonctions de cadre en marketing opérationnel, stratégie "
            "commerciale, étude de marché et communication d'entreprise."
        ),
        "source_document": "https://isb.tn/marketing/",
    },
    {
        "code": "ISB-LIC-RH",
        "school_code": "isb",
        "title": "Licence en Gestion des Ressources Humaines",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Gestion des Ressources Humaines (GRH)",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Connaissances théoriques et pratiques en recrutement, gestion des compétences, "
            "droit social et pilotage des ressources humaines."
        ),
        "source_document": "https://isb.tn/ressources-humaines/",
    },
    {
        "code": "ISB-LIC-ECO",
        "school_code": "isb",
        "title": "Licence Nationale en Business Economics",
        "degree_level": "licence",
        "degree_title": "Licence en Sciences Économiques — Business Economics",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation d'économistes d'entreprise et analystes économiques dotés de "
            "compétences quantitatives, techniques et décisionnelles."
        ),
        "source_document": "https://isb.tn/business-economics-2/",
    },
    {
        "code": "ISB-LIC-TRANSPORT",
        "school_code": "isb",
        "title": "Licence Nationale en Transport et Logistique",
        "degree_level": "licence",
        "degree_title": "Licence en Sciences Économiques — Transport et Logistique",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation spécialisée en économie du transport, gestion des flux logistiques "
            "internationaux et organisation des chaînes d'approvisionnement."
        ),
        "source_document": "https://isb.tn/transport-et-logistique/",
    },
    {
        "code": "ISB-LIC-DROIT-AFF",
        "school_code": "isb",
        "title": "Licence Nationale en Droit des Affaires",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Droit — Droit des Affaires",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Maîtrise des principes fondamentaux du droit, droit commercial, droit des "
            "sociétés et environnement juridique des affaires."
        ),
        "source_document": "https://isb.tn/droit-des-affaires-2/",
    },
    {
        "code": "ISB-LIC-DROIT-PRIV",
        "school_code": "isb",
        "title": "Licence Nationale en Droit Privé",
        "degree_level": "licence",
        "degree_title": "Licence Nationale en Droit Privé",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation juridique approfondie en droit civil, droit des obligations, "
            "procédure civile et droit privé national et comparé."
        ),
        "source_document": "https://isb.tn/droit-prive-2/",
    },
    # ── ISB : Mastères Professionnels, MSc & MBA ─────────────────────────────
    {
        "code": "ISB-MASTER-MGMT",
        "school_code": "isb",
        "title": "Master of Business Administration (MBA)",
        "degree_level": "master",
        "degree_title": "Master of Business Administration (MBA — Anglais)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Programme MBA en anglais à l'ISB Sfax axé sur la direction d'entreprise, "
            "la stratégie internationale, le leadership et le pilotage managérial."
        ),
        "source_document": "https://isb.tn/program-mba/",
    },
    {
        "code": "ISB-MASTER-MMD-FR",
        "school_code": "isb",
        "title": "Mastère en Marketing Digital (FR)",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel en Marketing Digital (Français)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation (120 crédits, en français) aux stratégies digitales, acquisition, "
            "data marketing et pilotage de campagnes numériques avec des praticiens."
        ),
        "source_document": "https://isb.tn/mmd/",
    },
    {
        "code": "ISB-MASTER-MMD-EN",
        "school_code": "isb",
        "title": "Master of Science (MSc) in Digital Marketing (ENG)",
        "degree_level": "master",
        "degree_title": "Master in Digital Marketing (Anglais)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Programme enseigné en anglais consacré au marketing digital avancé, "
            "e-commerce, analytique client et stratégie de marque internationale."
        ),
        "source_document": "https://isb.tn/mmd-en/",
    },
    {
        "code": "ISB-MASTER-MPC",
        "school_code": "isb",
        "title": "Mastère Professionnel en Comptabilité",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel en Comptabilité (MPC)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Mastère (en français) préparant aux fonctions d'expert-comptable, "
            "commissaire aux comptes et direction financière et fiscale."
        ),
        "source_document": "https://isb.tn/program-mpc/",
    },
    {
        "code": "ISB-MASTER-MINF",
        "school_code": "isb",
        "title": "Mastère Finance d'Entreprise & Ingénierie Financière",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel en Finance d'Entreprise & Ingénierie Financière",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation (en français, option finance digitale) aux montages financiers, "
            "évaluation d'entreprises, gestion de trésorerie et ingénierie financière."
        ),
        "source_document": "https://isb.tn/program-minf/",
    },
    {
        "code": "ISB-MASTER-MSF",
        "school_code": "isb",
        "title": "Master of Science (MSc) in Finance (ENG)",
        "degree_level": "master",
        "degree_title": "Master of Science in Finance (Anglais)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Master enseigné en anglais couvrant les marchés financiers internationaux, "
            "la gestion de portefeuille, la finance quantitative et le risque."
        ),
        "source_document": "https://isb.tn/program-msf/",
    },
    {
        "code": "ISB-MASTER-MBL",
        "school_code": "isb",
        "title": "Master in Business Law (ENG)",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel Co-construit en Droit des Affaires (Anglais)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Programme co-construit de 120 crédits en anglais en droit international "
            "des affaires, contrats commerciaux et gouvernance d'entreprise."
        ),
        "source_document": "https://isb.tn/master-in-business-law-english/",
    },
    {
        "code": "ISB-MASTER-MKT-SANTE",
        "school_code": "isb",
        "title": "Mastère Marketing des Produits et Services de Santé",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel Marketing des Produits et Services de Santé",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation spécialisée en management des services de santé, marketing "
            "pharmaceutique, réglementation médicale et stratégie commerciale santé."
        ),
        "source_document": "https://isb.tn/comptabilite-2/",
    },
    {
        "code": "ISB-MASTER-MKT-DIST",
        "school_code": "isb",
        "title": "Mastère Marketing : Distribution et Relation Client",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel Marketing, Distribution et Relation Client",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Pilotage des réseaux de distribution, gestion de la relation client (CRM), "
            "outils digitaux commerciaux et expérience client multicanale."
        ),
        "source_document": "https://isb.tn/marketing-distribution-et-relation-client/",
    },
    {
        "code": "ISB-MASTER-AGRO",
        "school_code": "isb",
        "title": "Mastère Management & Marketing des Produits Agroalimentaires",
        "degree_level": "master",
        "degree_title": "Mastère Co-construit Management & Marketing Agroalimentaire",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation co-construite dédiée au marketing agroalimentaire, export, "
            "transformation, digitalisation, big data analysis, CRM et ERP."
        ),
        "source_document": "https://isb.tn/management-et-marketing-des-produits-agroalimentaires/",
    },
    {
        "code": "ISB-MASTER-AUDIT",
        "school_code": "isb",
        "title": "Mastère Professionnel en Audit Interne",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel en Audit Interne",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation spécialisée en contrôle interne, audit organisationnel et financier, "
            "management des risques et gouvernance des entreprises."
        ),
        "source_document": "https://isb.tn/audit-interne/",
    },
    {
        "code": "ISB-MASTER-FIN-ISL",
        "school_code": "isb",
        "title": "Mastère Professionnel en Finance Islamique",
        "degree_level": "master",
        "degree_title": "Mastère Professionnel en Finance Islamique",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Maîtrise des principes, instruments et techniques bancaires et financières "
            "conformes à la finance islamique, au microcrédit et aux marchés islamiques."
        ),
        "source_document": "https://isb.tn/finance-islamique/",
    },
    # ── ISA : Institut Supérieur d'Architecture ──────────────────────────────
    {
        "code": "ISA-ARCHI-1",
        "school_code": "isa",
        "title": "Diplôme du Premier Cycle d'Études en Architecture",
        "degree_level": "licence",
        "degree_title": "Premier Cycle d'Études en Architecture (2 ans / 6 ans DNA)",
        "duration_years": 2,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Deux premières années du cursus d'architecture (6 ans au total : "
            "2 ans 1er cycle + 4 ans 2ème cycle) dispensées principalement en français : "
            "ateliers pratiques, cours intégrés, workshops et stages."
        ),
        "source_document": "https://isa.tn/formation-en-architecture-en-tunisie-cursus-diplome-isa-sfax/",
    },
    {
        "code": "ISA-ARCHI-2",
        "school_code": "isa",
        "title": "Deuxième Cycle — Diplôme National d'Architecte",
        "degree_level": "master",
        "degree_title": "Diplôme National d'Architecte (DNA — 4 ans 2ème cycle)",
        "duration_years": 4,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Quatre années de deuxième cycle couronnées par le Diplôme National "
            "d'Architecte (cursus total de 6 ans) : urbanisme, ateliers de projet, "
            "séminaires, voyages d'étude et projet de fin d'études."
        ),
        "source_document": "https://isa.tn/formation-en-architecture-en-tunisie-cursus-diplome-isa-sfax/",
    },
    {
        "code": "ISA-LIC-DESIGN",
        "school_code": "isa",
        "title": "Licence en Architecture d'Intérieur & Design d'Espace",
        "degree_level": "licence",
        "degree_title": "Bachelor en Architecture d'Intérieur",
        "duration_years": 3,
        "study_modes": ["PRESENTIEL"],
        "description": (
            "Formation en aménagement d'espaces résidentiels et professionnels, "
            "design d'environnement, mobilier, matériaux innovants et rendu 3D."
        ),
        "source_document": "TODO(corpus): ISA_catalogue_design_2026.pdf",
    },
]

# ---------------------------------------------------------------------------
# 4. Comptes de démonstration — core.accounts + core.account_roles
# ---------------------------------------------------------------------------
DEMO_ACCOUNTS = [
    {
        "email": "admin@smartcampus.tn",
        "full_name": "Admin SmartCampus",
        "auth_provider": "EMAIL_OTP",
        "department": "Direction des Systèmes d'Information",
        "role_code": "admin",
        "school_scope": None,
    },
    {
        "email": "responsable.iit@smartcampus.tn",
        "full_name": "Dr. Mohamed Ben Salah (Resp. IIT)",
        "auth_provider": "EMAIL_OTP",
        "department": "Département Ingénierie & Technologies IIT",
        "role_code": "responsable",
        "school_scope": "iit",
    },
    {
        "email": "responsable.isb@smartcampus.tn",
        "full_name": "Dr. Leila Trabelsi (Resp. ISB)",
        "auth_provider": "EMAIL_OTP",
        "department": "Département Gestion, Finance & Marketing ISB",
        "role_code": "responsable",
        "school_scope": "isb",
    },
    {
        "email": "responsable.isa@smartcampus.tn",
        "full_name": "Arch. Karim Mansour (Resp. ISA)",
        "auth_provider": "EMAIL_OTP",
        "department": "Département Architecture & Urbanisme ISA",
        "role_code": "responsable",
        "school_scope": "isa",
    },
    {
        "email": "rh@smartcampus.tn",
        "full_name": "Sonia Khemir (Chargée Admissions)",
        "auth_provider": "EMAIL_OTP",
        "department": "Service Recrutement & Admissions NAU",
        "role_code": "rh",
        "school_scope": None,
    },
    {
        "email": "direction@smartcampus.tn",
        "full_name": "Direction Générale NAU",
        "auth_provider": "SSO",
        "department": "Direction Générale",
        "role_code": "direction",
        "school_scope": None,
    },
    {
        "email": "candidat.test@gmail.com",
        "full_name": "Ahmed Ben Ahmed",
        "auth_provider": "GOOGLE_OAUTH",
        "department": None,
        "role_code": "student",
        "school_scope": None,
    },
]


# ===========================================================================
# Seed functions (strictement idempotentes)
# ===========================================================================


async def seed_schools(session: AsyncSession) -> None:
    """Insère ou met à jour les 3 écoles (IIT, ISB, ISA) — idempotent."""
    log.info("── Seeding core.school …")
    for s in SCHOOLS:
        await session.execute(
            text(
                """
                INSERT INTO core.school (code, name, is_extension)
                VALUES (:code, :name, :is_extension)
                ON CONFLICT (code) DO UPDATE
                SET name = EXCLUDED.name,
                    is_extension = EXCLUDED.is_extension,
                    updated_at = NOW()
                """
            ),
            s,
        )
    await session.commit()
    log.info("   ✓ core.school : %d établissements vérifiés", len(SCHOOLS))


async def seed_roles(session: AsyncSession) -> None:
    """Insère les 5 rôles applicatifs — idempotent."""
    log.info("── Seeding core.roles …")
    for r in ROLES:
        await session.execute(
            text(
                """
                INSERT INTO core.roles (code, label, description)
                VALUES (:code, :label, :description)
                ON CONFLICT (code) DO UPDATE
                SET label = EXCLUDED.label,
                    description = EXCLUDED.description
                """
            ),
            r,
        )
    await session.commit()
    log.info("   ✓ core.roles : %d rôles vérifiés", len(ROLES))


async def seed_programs(session: AsyncSession) -> dict[str, str]:
    """Insère les programmes pédagogiques. Retourne {code -> uuid}."""
    log.info("── Seeding core.program …")
    program_ids: dict[str, str] = {}

    for p in PROGRAMS:
        result = await session.execute(
            text(
                """
                INSERT INTO core.program
                    (code, school_code, title, degree_level, degree_title,
                     duration_years, study_modes, description, source_document)
                VALUES
                    (:code, :school_code, :title, :degree_level, :degree_title,
                     :duration_years, :study_modes, :description, :source_document)
                ON CONFLICT (code) DO UPDATE
                SET title = EXCLUDED.title,
                    degree_level = EXCLUDED.degree_level,
                    degree_title = EXCLUDED.degree_title,
                    duration_years = EXCLUDED.duration_years,
                    study_modes = EXCLUDED.study_modes,
                    description = EXCLUDED.description,
                    source_document = EXCLUDED.source_document,
                    updated_at = NOW()
                RETURNING id
                """
            ),
            {**p, "study_modes": p["study_modes"]},
        )
        row = result.fetchone()
        if row:
            program_ids[p["code"]] = str(row[0])
        else:
            existing = await session.execute(
                text("SELECT id FROM core.program WHERE code = :code"),
                {"code": p["code"]},
            )
            program_ids[p["code"]] = str(existing.scalar_one())

    await session.commit()
    log.info("   ✓ core.program : %d programmes prêts", len(program_ids))
    return program_ids


# Grilles tarifaires officielles vérifiées verbatim dans backend/data/corpus/
# (Aucun tarif inventé pour les programmes sans grille publiée dans le corpus officiel.)
OFFICIAL_PROGRAM_FEES: tuple[dict[str, object], ...] = (
    {
        "program_code": "IIT-ING-GLID",
        "tuition_amount": 7002.00,
        "payment_schedule": (
            "Frais national : 778 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    {
        "program_code": "IIT-ING-ARSI",
        "tuition_amount": 7002.00,
        "payment_schedule": (
            "Frais national : 778 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    {
        "program_code": "IIT-ING-DSIA",
        "tuition_amount": 7002.00,
        "payment_schedule": (
            "Frais national : 778 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-informatique-2/",
    },
    {
        "program_code": "IIT-ING-MECA",
        "tuition_amount": 5499.00,
        "payment_schedule": (
            "Frais national : 611 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-mecanique-2/",
    },
    {
        "program_code": "IIT-ING-INDUS",
        "tuition_amount": 5499.00,
        "payment_schedule": (
            "Frais national : 611 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-industriel-2/",
    },
    {
        "program_code": "IIT-ING-CIVIL",
        "tuition_amount": 5004.00,
        "payment_schedule": (
            "Frais national : 556 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/filieres-ingenieur/genie-civil/",
    },
    {
        "program_code": "IIT-PREPA",
        "tuition_amount": 5004.00,
        "payment_schedule": (
            "Frais national : 556 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 234 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/prepa/",
    },
    {
        "program_code": "IIT-LIC-INFO",
        "tuition_amount": 6003.00,
        "payment_schedule": (
            "Frais national : 667 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 189 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/genie-logiciel-systemes-intelligents/",
    },
    {
        "program_code": "ISA-ARCHI-1",
        "tuition_amount": 6984.00,
        "payment_schedule": (
            "Frais national : 776 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 278 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/architecture-2/",
    },
    {
        "program_code": "ISA-ARCHI-2",
        "tuition_amount": 6984.00,
        "payment_schedule": (
            "Frais national : 776 DT / 9 mois (1ère année) + 800 DT droit d'inscription ; "
            "International : 278 € / 9 mois + 800 € ; majoration +5 %/an à partir de la 2e année."
        ),
        "source_document": "https://iit.tn/architecture-2/",
    },
)


PROGRAM_PREREQUISITES: tuple[tuple[str, str, str, float | None, str, str], ...] = (
    # IIT Génie Info (GLID, ARSI, DSIA)
    (
        "IIT-ING-GLID",
        "bac",
        "Baccalauréat Mathématiques / Sciences / Info",
        12.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-GLID",
        "prepa",
        "Concours National aux Écoles d'Ingénieurs",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-GLID",
        "passerelle",
        "Licence Informatique ou équivalent (Bac+3)",
        12.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-ARSI",
        "bac",
        "Baccalauréat Mathématiques / Sciences / Technique",
        11.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-ARSI",
        "prepa",
        "Prépa Intégrée ou Concours National",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-DSIA",
        "bac",
        "Baccalauréat Mathématiques ou Sciences",
        12.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-DSIA",
        "prepa",
        "Concours National aux Écoles d'Ingénieurs",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-DSIA",
        "passerelle",
        "Licence Data / Info / Mathématiques appliquées",
        12.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    # IIT Autres Génies (Mécanique, Industriel, Énergétique, Civil)
    (
        "IIT-ING-MECA",
        "bac",
        "Baccalauréat Technique, Maths ou Sciences",
        11.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-MECA",
        "prepa",
        "Prépa MP / PC / PT ou Concours National",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-INDUS",
        "bac",
        "Baccalauréat Scientifique ou Technique",
        11.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-INDUS",
        "prepa",
        "Prépa Scientifique ou Concours National",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-ENER",
        "bac",
        "Baccalauréat Sciences, Maths ou Technique",
        11.50,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-CIVIL",
        "bac",
        "Baccalauréat Sciences, Maths ou Technique",
        12.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    (
        "IIT-ING-CIVIL",
        "prepa",
        "Prépa MP / PC / PT ou Concours National",
        10.00,
        "",
        "https://iit.tn/test/procedure-et-frais-dinscription/",
    ),
    # IIT Prépa & Licence
    (
        "IIT-PREPA",
        "bac",
        "Baccalauréat Sciences, Maths ou Technique",
        12.50,
        "",
        "https://iit.tn/prepa/",
    ),
    (
        "IIT-LIC-INFO",
        "bac",
        "Baccalauréat toutes filières scientifiques",
        10.00,
        "",
        "https://iit.tn/genie-logiciel-systemes-intelligents/",
    ),
    # ISB Business, Gestion, Économie & Droit (sources officielles https://isb.tn/)
    (
        "ISB-LIC-BUSINESS",
        "bac",
        "Baccalauréat Économie / Gestion ou Général",
        11.00,
        "Prérequis officiel : Bac (enseignement en anglais, 180 crédits).",
        "https://isb.tn/program-lba/",
    ),
    (
        "ISB-LIC-BI",
        "bac",
        "Baccalauréat",
        None,
        "Prérequis officiel : Bac (programme bilingue Business Intelligence).",
        "https://isb.tn/business-intelligence/",
    ),
    (
        "ISB-LIC-MGMT",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Gestion — Management.",
        "https://isb.tn/management/",
    ),
    (
        "ISB-LIC-COMPTA",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Comptabilité.",
        "https://isb.tn/comptabilite/",
    ),
    (
        "ISB-LIC-FINANCE",
        "bac",
        "Baccalauréat Économie / Gestion ou Maths",
        11.50,
        "Licence Nationale en Finance.",
        "https://isb.tn/finance/",
    ),
    (
        "ISB-LIC-LOGISTIQUE",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Logistique et Production.",
        "https://isb.tn/logistique-et-production/",
    ),
    (
        "ISB-LIC-MARKETING",
        "bac",
        "Baccalauréat toutes filières",
        10.00,
        "Licence Nationale en Marketing.",
        "https://isb.tn/marketing/",
    ),
    (
        "ISB-LIC-RH",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Gestion des Ressources Humaines.",
        "https://isb.tn/ressources-humaines/",
    ),
    (
        "ISB-LIC-ECO",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Sciences Économiques (Business Economics).",
        "https://isb.tn/business-economics-2/",
    ),
    (
        "ISB-LIC-TRANSPORT",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Économie du Transport et de la Logistique.",
        "https://isb.tn/transport-et-logistique/",
    ),
    (
        "ISB-LIC-DROIT-AFF",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Droit des Affaires.",
        "https://isb.tn/droit-des-affaires-2/",
    ),
    (
        "ISB-LIC-DROIT-PRIV",
        "bac",
        "Baccalauréat",
        None,
        "Licence Nationale en Droit Privé.",
        "https://isb.tn/droit-prive-2/",
    ),
    (
        "ISB-MASTER-MGMT",
        "licence",
        "Licence en Sciences de Gestion / Économie",
        12.50,
        "Prérequis officiel : Licence (MBA en anglais).",
        "https://isb.tn/program-mba/",
    ),
    (
        "ISB-MASTER-MGMT",
        "passerelle",
        "Diplôme Bac+3 équivalent avec entretien",
        12.00,
        "Admission sur dossier et entretien commission pédagogique ISB.",
        "https://isb.tn/program-mba/",
    ),
    (
        "ISB-MASTER-MMD-FR",
        "licence",
        "Licence ou diplôme équivalent (120 crédits)",
        None,
        "Prérequis officiel : Licence (enseignement en français).",
        "https://isb.tn/mmd/",
    ),
    (
        "ISB-MASTER-MMD-EN",
        "licence",
        "Licence ou maîtrise en gestion / ingénierie ou diplôme équivalent",
        None,
        "Maîtrise du français et de l'anglais requise + dossier et entretien.",
        "https://isb.tn/mmd-en/",
    ),
    (
        "ISB-MASTER-MPC",
        "licence",
        "Licence en Comptabilité / Gestion ou équivalent",
        None,
        "Prérequis officiel : Licence (enseignement en français).",
        "https://isb.tn/program-mpc/",
    ),
    (
        "ISB-MASTER-MINF",
        "licence",
        "Licence ou maîtrise en gestion, finance ou comptabilité ou équivalent",
        None,
        "Examen de dossier par la commission suivi d'un entretien de sélection.",
        "https://isb.tn/program-minf/",
    ),
    (
        "ISB-MASTER-MSF",
        "licence",
        "Licence en Finance, Gestion, Économie ou équivalent",
        None,
        "Prérequis officiel : Licence (enseignement en anglais).",
        "https://isb.tn/program-msf/",
    ),
    (
        "ISB-MASTER-MBL",
        "licence",
        "Licence en Droit, Gestion ou diplôme équivalent (120 crédits)",
        None,
        "Prérequis officiel : Licence (co-construit en anglais).",
        "https://isb.tn/master-in-business-law-english/",
    ),
    (
        "ISB-MASTER-MKT-SANTE",
        "licence",
        "Licence ou diplôme équivalent",
        None,
        "Admission sur examen de dossier par la commission pédagogique ISB.",
        "https://isb.tn/comptabilite-2/",
    ),
    (
        "ISB-MASTER-MKT-DIST",
        "licence",
        "Licence ou diplôme équivalent",
        None,
        "Admission sur examen de dossier par la commission pédagogique ISB.",
        "https://isb.tn/marketing-distribution-et-relation-client/",
    ),
    (
        "ISB-MASTER-AGRO",
        "licence",
        "Licence ou diplôme équivalent",
        None,
        "Mastère professionnel co-construit (dossier + entretien ISB).",
        "https://isb.tn/management-et-marketing-des-produits-agroalimentaires/",
    ),
    (
        "ISB-MASTER-AUDIT",
        "licence",
        "Licence en Gestion, Comptabilité, Finance ou équivalent",
        None,
        "Admission sur examen de dossier par la commission pédagogique ISB.",
        "https://isb.tn/audit-interne/",
    ),
    (
        "ISB-MASTER-FIN-ISL",
        "licence",
        "Licence en Finance, Gestion, Économie ou équivalent",
        None,
        "Admission sur examen de dossier par la commission pédagogique ISB.",
        "https://isb.tn/finance-islamique/",
    ),
    # ISA Architecture & Design
    (
        "ISA-ARCHI-1",
        "bac",
        "Baccalauréat Sciences, Maths ou Technique",
        11.50,
        "Procédure ISA : 1) Préinscription, 2) Entretien département, 3) Dossier complet.",
        "https://isa.tn/admission-architecture-en-tunisie/",
    ),
    (
        "ISA-ARCHI-2",
        "passerelle",
        "Diplôme 1er Cycle Architecture (Bac+3)",
        12.00,
        "Cursus total Architecture : 2 ans 1er cycle + 4 ans 2ème cycle (DNA).",
        "https://isa.tn/formation-en-architecture-en-tunisie-cursus-diplome-isa-sfax/",
    ),
    (
        "ISA-LIC-DESIGN",
        "bac",
        "Baccalauréat toutes filières + entretien artistique",
        10.00,
        "",
        "TODO(corpus): ISA_catalogue_design_2026.pdf",
    ),
)


async def seed_program_fees(
    session: AsyncSession, program_ids: dict[str, str]
) -> None:
    """Insère les grilles tarifaires officielles vérifiées — supprime tout placeholder démo."""
    log.info("── Seeding core.program_fee (tarifs officiels vérifiés uniquement) …")

    # Purge any legacy invented/demo placeholder fee rows
    await session.execute(
        text(
            "DELETE FROM core.program_fee "
            "WHERE source_document = 'TODO(corpus): demo_seed_placeholder'"
        )
    )

    count = 0
    for fee in OFFICIAL_PROGRAM_FEES:
        prog_id = program_ids.get(str(fee["program_code"]))
        if not prog_id:
            continue

        await session.execute(
            text(
                """
                INSERT INTO core.program_fee
                    (program_id, academic_year, tuition_amount, currency,
                     payment_schedule, effective_from, source_document)
                VALUES
                    (:program_id, '2026-2027', :tuition_amount, 'TND',
                     :payment_schedule, :effective_from, :source_document)
                ON CONFLICT (program_id, academic_year, effective_from) DO UPDATE
                SET tuition_amount = EXCLUDED.tuition_amount,
                    payment_schedule = EXCLUDED.payment_schedule,
                    source_document = EXCLUDED.source_document
                """
            ),
            {
                "program_id": prog_id,
                "tuition_amount": fee["tuition_amount"],
                "payment_schedule": fee["payment_schedule"],
                "effective_from": date(2026, 9, 1),
                "source_document": fee["source_document"],
            },
        )
        count += 1

    await session.commit()
    log.info("   ✓ core.program_fee : %d grilles tarifaires officielles configurées", count)


async def seed_program_prerequisites(
    session: AsyncSession, program_ids: dict[str, str]
) -> None:
    """Insère les règles d'éligibilité Gatekeeper pour chaque filière — idempotent."""
    log.info("── Seeding core.program_prerequisite …")

    for prog_code, track, diploma, min_avg, notes, prereq_source in PROGRAM_PREREQUISITES:
        prog_id = program_ids.get(prog_code)
        if not prog_id:
            continue

        existing = await session.execute(
            text(
                """
                SELECT 1 FROM core.program_prerequisite
                WHERE program_id = :program_id
                  AND entry_track = :entry_track
                  AND required_diploma = :required_diploma
                """
            ),
            {
                "program_id": prog_id,
                "entry_track": track,
                "required_diploma": diploma,
            },
        )
        if not existing.fetchone():
            await session.execute(
                text(
                    """
                    INSERT INTO core.program_prerequisite
                        (program_id, entry_track, required_diploma, min_average,
                         notes, source_document)
                    VALUES
                        (:program_id, :entry_track, :required_diploma, :min_average,
                         :notes, :source_document)
                    """
                ),
                {
                    "program_id": prog_id,
                    "entry_track": track,
                    "required_diploma": diploma,
                    "min_average": min_avg,
                    "notes": notes,
                    "source_document": prereq_source,
                },
            )
        else:
            await session.execute(
                text(
                    """
                    UPDATE core.program_prerequisite
                    SET source_document = :source_document,
                        notes = :notes
                    WHERE program_id = :program_id
                      AND entry_track = :entry_track
                      AND required_diploma = :required_diploma
                    """
                ),
                {
                    "program_id": prog_id,
                    "entry_track": track,
                    "required_diploma": diploma,
                    "notes": notes,
                    "source_document": prereq_source,
                },
            )

    await session.commit()
    log.info(
        "   ✓ core.program_prerequisite : %d prérequis vérifiés",
        len(PROGRAM_PREREQUISITES),
    )


async def seed_admission_campaigns(session: AsyncSession) -> None:
    """Insère une campagne d'admission 2026-2027 ouverte par école — idempotent."""
    log.info("── Seeding core.admission_campaign …")

    now = datetime.now(UTC)
    campaigns = [
        {
            "school_code": "iit",
            "academic_year": "2026-2027",
            "phase_name": "Campagne Principale Admissions IIT 2026-2027",
            "opens_at": now - timedelta(days=10),
            "closes_at": now + timedelta(days=120),
            "source_document": "https://iit.tn/test/inscription/",
        },
        {
            "school_code": "isb",
            "academic_year": "2026-2027",
            "phase_name": "Campagne Principale Admissions ISB 2026-2027",
            "opens_at": now - timedelta(days=10),
            "closes_at": now + timedelta(days=120),
            "source_document": "https://isb.tn/pre-inscription/",
        },
        {
            "school_code": "isa",
            "academic_year": "2026-2027",
            "phase_name": "Campagne Principale Admissions ISA 2026-2027",
            "opens_at": now - timedelta(days=10),
            "closes_at": now + timedelta(days=120),
            "source_document": "https://isa.tn/pre-inscription/",
        },
    ]

    for c in campaigns:
        existing = await session.execute(
            text(
                """
                SELECT 1 FROM core.admission_campaign
                WHERE school_code = :school_code
                  AND academic_year = :academic_year
                  AND phase_name = :phase_name
                """
            ),
            {
                "school_code": c["school_code"],
                "academic_year": c["academic_year"],
                "phase_name": c["phase_name"],
            },
        )
        if not existing.fetchone():
            await session.execute(
                text(
                    """
                    INSERT INTO core.admission_campaign
                        (school_code, academic_year, phase_name,
                         opens_at, closes_at, is_open, source_document)
                    VALUES
                        (:school_code, :academic_year, :phase_name,
                         :opens_at, :closes_at, TRUE, :source_document)
                    """
                ),
                c,
            )
        else:
            await session.execute(
                text(
                    """
                    UPDATE core.admission_campaign
                    SET source_document = :source_document
                    WHERE school_code = :school_code
                      AND academic_year = :academic_year
                      AND phase_name = :phase_name
                    """
                ),
                {
                    "school_code": c["school_code"],
                    "academic_year": c["academic_year"],
                    "phase_name": c["phase_name"],
                    "source_document": c["source_document"],
                },
            )

    await session.commit()
    log.info("   ✓ core.admission_campaign : 3 campagnes actives")


async def seed_accounts_and_roles(session: AsyncSession) -> dict[str, str]:
    """Insère les comptes de démonstration et leurs rôles — idempotent.
    Retourne {email -> account_uuid}.
    """
    log.info("── Seeding core.accounts + core.account_roles …")
    account_ids: dict[str, str] = {}

    for acc in DEMO_ACCOUNTS:
        await session.execute(
            text(
                """
                INSERT INTO core.accounts
                    (email, full_name, auth_provider, department, is_active,
                     email_verified_at)
                VALUES
                    (:email, :full_name, :auth_provider, :department, TRUE, NOW())
                ON CONFLICT (email) DO UPDATE
                SET full_name = EXCLUDED.full_name,
                    department = EXCLUDED.department,
                    updated_at = NOW()
                """
            ),
            {
                "email": acc["email"],
                "full_name": acc["full_name"],
                "auth_provider": acc["auth_provider"],
                "department": acc["department"],
            },
        )

        acc_id_row = await session.execute(
            text("SELECT id FROM core.accounts WHERE email = :email"),
            {"email": acc["email"]},
        )
        account_id = str(acc_id_row.scalar_one())
        account_ids[acc["email"]] = account_id

        role_result = await session.execute(
            text("SELECT id FROM core.roles WHERE code = :code"),
            {"code": acc["role_code"]},
        )
        role_id = role_result.scalar_one()

        existing_role = await session.execute(
            text(
                """
                SELECT 1 FROM core.account_roles
                WHERE account_id = :account_id
                  AND role_id = :role_id
                  AND COALESCE(school_scope, 'GLOBAL') = COALESCE(:school_scope, 'GLOBAL')
                """
            ),
            {
                "account_id": account_id,
                "role_id": role_id,
                "school_scope": acc["school_scope"],
            },
        )
        if not existing_role.fetchone():
            await session.execute(
                text(
                    """
                    INSERT INTO core.account_roles
                        (account_id, role_id, school_scope, responsibility_scope)
                    VALUES
                        (:account_id, :role_id, :school_scope, 'ALL')
                    """
                ),
                {
                    "account_id": account_id,
                    "role_id": role_id,
                    "school_scope": acc["school_scope"],
                },
            )

    await session.commit()
    log.info("   ✓ core.accounts : %d comptes prêts", len(account_ids))
    return account_ids


async def seed_candidate_and_grades(
    session: AsyncSession, account_ids: dict[str, str]
) -> str:
    """Insère un candidat de démonstration avec profil et matières déclarées."""
    log.info("── Seeding candidate de test + matières déclarées …")

    student_account_id = account_ids.get("candidat.test@gmail.com")

    # 1. Candidat
    await session.execute(
        text(
            """
            INSERT INTO core.candidate
                (account_id, candidate_number, email, birth_date,
                 status, school_target, owner)
            VALUES
                (:account_id, 'CAND-2026-0001', 'candidat.test@gmail.com', '2005-06-15',
                 'AUTHENTICATED', 'iit', 'JARVIS')
            ON CONFLICT (candidate_number) DO UPDATE
            SET school_target = EXCLUDED.school_target,
                status = EXCLUDED.status,
                updated_at = NOW()
            """
        ),
        {"account_id": student_account_id},
    )

    cand_row = await session.execute(
        text("SELECT id FROM core.candidate WHERE candidate_number = 'CAND-2026-0001'")
    )
    candidate_id = str(cand_row.scalar_one())

    # 2. Profil
    await session.execute(
        text(
            """
            INSERT INTO core.candidate_profile
                (candidate_id, current_education_level, current_specialty,
                 declared_overall_avg, preferred_language, summary, facts)
            VALUES
                (:candidate_id, 'BAC', 'Sciences Expérimentales', 14.50, 'FR',
                 'Candidat titulaire d''un Bac Sciences avec mention bien.',
                 '{"interet": "IA", "motivation": "Devenir ingénieur en IA"}'::jsonb)
            ON CONFLICT (candidate_id) DO UPDATE
            SET current_education_level = EXCLUDED.current_education_level,
                current_specialty = EXCLUDED.current_specialty,
                declared_overall_avg = EXCLUDED.declared_overall_avg,
                summary = EXCLUDED.summary,
                updated_at = NOW()
            """
        ),
        {"candidate_id": candidate_id},
    )

    # 3. Matières déclarées (Baccalauréat)
    grades = [
        ("Mathématiques", 15.50, 20.00, 4.0),
        ("Sciences Physiques", 14.00, 20.00, 4.0),
        ("Informatique & Algorithmique", 17.50, 20.00, 3.0),
        ("Français", 13.00, 20.00, 2.0),
        ("Anglais", 16.50, 20.00, 2.0),
        ("Philosophie", 11.00, 20.00, 1.0),
    ]

    for subject, mark, scale, coeff in grades:
        existing_grade = await session.execute(
            text(
                """
                SELECT 1 FROM core.declared_grades
                WHERE candidate_id = :candidate_id
                  AND diploma_stage = 'BAC'
                  AND subject_name = :subject_name
                """
            ),
            {"candidate_id": candidate_id, "subject_name": subject},
        )
        if not existing_grade.fetchone():
            await session.execute(
                text(
                    """
                    INSERT INTO core.declared_grades
                        (candidate_id, academic_year, diploma_stage, subject_name,
                         grade_value, grade_scale, coefficient, entry_source, confidence_score)
                    VALUES
                        (:candidate_id, '2025-2026', 'BAC', :subject_name,
                         :grade_value, :grade_scale, :coefficient, 'DECLARED_CHAT', 1.0)
                    """
                ),
                {
                    "candidate_id": candidate_id,
                    "subject_name": subject,
                    "grade_value": mark,
                    "grade_scale": scale,
                    "coefficient": coeff,
                },
            )

    await session.commit()
    log.info("   ✓ core.candidate : CAND-2026-0001 (Ahmed Ben Ahmed)")
    log.info("   ✓ core.candidate_profile : profil Bac Sciences (moyenne 14.50)")
    log.info("   ✓ core.declared_grades : %d matières déclarées", len(grades))
    return candidate_id


async def seed_slots(
    session: AsyncSession, account_ids: dict[str, str]
) -> None:
    """Insère 12 créneaux d'entretien FREE pour IIT, ISB et ISA — idempotent."""
    log.info("── Seeding core.slot …")

    responsables = [
        ("responsable.iit@smartcampus.tn", "iit", "Salle Entretiens IIT — Bâtiment A, Bureau 102"),
        ("responsable.isb@smartcampus.tn", "isb", "Salle Entretiens ISB — Bâtiment B, Bureau 204"),
        ("responsable.isa@smartcampus.tn", "isa", "Atelier Architecture ISA — Bureau 301"),
    ]

    base_date = date.today() + timedelta(days=3)

    for email, school_code, location in responsables:
        resp_id = account_ids.get(email)
        if not resp_id:
            continue

        for day_offset in range(4):
            slot_date = base_date + timedelta(days=day_offset * 2)
            start_hour = 9 if school_code == "iit" else (11 if school_code == "isa" else 14)
            start_time = datetime(
                slot_date.year, slot_date.month, slot_date.day, start_hour, 0, tzinfo=UTC
            )

            await session.execute(
                text(
                    """
                    INSERT INTO core.slot
                        (responsable_id, school_code, start_time, end_time,
                         room_or_link, status)
                    VALUES
                        (:responsable_id, :school_code, :start_time, :end_time,
                         :location, 'FREE')
                    ON CONFLICT (responsable_id, start_time) DO NOTHING
                    """
                ),
                {
                    "responsable_id": resp_id,
                    "school_code": school_code,
                    "start_time": start_time,
                    "end_time": start_time + timedelta(minutes=30),
                    "location": location,
                },
            )

    await session.commit()
    log.info("   ✓ core.slot : 12 créneaux d'entretien FREE configurés")


# ===========================================================================
# Main
# ===========================================================================


async def main() -> None:
    log.info("=" * 65)
    log.info("  SmartCampus AI — Seed de Démonstration (SA-18)")
    log.info("  DATABASE_URL : %s", DATABASE_URL.replace("smartcampus_app_secret", "***"))
    log.info("=" * 65)

    engine = create_async_engine(DATABASE_URL, echo=False)
    async_session = async_sessionmaker(engine, expire_on_commit=False)

    async with async_session() as session:
        # Vérification préalable
        result = await session.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = 'core' AND table_name = 'school'"
            )
        )
        if not result.scalar():
            log.error("❌ Tables introuvables. Appliquez d'abord les migrations.")
            sys.exit(1)

        await seed_schools(session)
        await seed_roles(session)
        program_ids = await seed_programs(session)
        await seed_program_fees(session, program_ids)
        await seed_program_prerequisites(session, program_ids)
        await seed_admission_campaigns(session)
        account_ids = await seed_accounts_and_roles(session)
        await seed_candidate_and_grades(session, account_ids)
        await seed_slots(session, account_ids)

    await engine.dispose()

    log.info("=" * 65)
    log.info("  ✅ SEED COMPLET & VALIDÉ AVEC SUCCÈS")
    log.info("  - 3 écoles NAU (IIT, ISB, ISA - Institut Supérieur d'Architecture)")
    log.info("  - 5 rôles RBAC (admin, responsable, rh, direction, student)")
    log.info("  - %d programmes pédagogiques & spécialités", len(PROGRAMS))
    log.info("  - Grilles tarifaires 2026-2027 configurées")
    log.info("  - Règles de prérequis Gatekeeper configurées")
    log.info("  - 3 campagnes d'admission actives")
    log.info("  - %d comptes utilisateurs et responsables", len(DEMO_ACCOUNTS))
    log.info("  - 1 candidat témoin avec relevé de notes")
    log.info("  - 12 créneaux d'entretien (IIT, ISB, ISA)")
    log.info("=" * 65)


if __name__ == "__main__":
    asyncio.run(main())
