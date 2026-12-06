from fastapi import APIRouter

from app.api.v1.endpoints import (
    appointments,
    auth,
    catalog,
    catalog_management,
    chat,
    documents,
    health,
    knowledge,
    orientation,
    preinscriptions,
    qcm,
    rag,
    responsable,
    voice_notes,
)

api_router = APIRouter()

# Include health endpoints under /api/v1/health
api_router.include_router(health.router, tags=["Health"])

# Include authentication, OAuth, JWT & INPDP consent endpoints under /api/v1/auth (SA-28)
api_router.include_router(
    auth.router,
    prefix="/auth",
    tags=["Authentication"],
)

# Include VISION conversational AI & LLM endpoints under /api/v1/chat (SA-36)
api_router.include_router(
    chat.router,
    prefix="/chat",
    tags=["Chat & LLM"],
)

# Include Whisper voice-note transcription and review endpoints under /api/v1/voice-notes
api_router.include_router(
    voice_notes.router,
    prefix="/voice-notes",
    tags=["Voice Notes & Whisper"],
)

# Include public catalog consultation endpoints under /api/v1/catalog (SA-21)
api_router.include_router(
    catalog.router,
    prefix="/catalog",
    tags=["Catalog Consultation"],
)

# Include admin catalog management endpoints under /api/v1/catalog (SA-20)
api_router.include_router(
    catalog_management.router,
    prefix="/catalog",
    tags=["Catalog Management"],
)

# Include VLM transcript extraction endpoints under /api/v1/documents (Bonus-1 / SA-42)
api_router.include_router(
    documents.router,
    prefix="/documents",
    tags=["Documents & VLM Extraction"],
)

# Include official RAG corpus document management endpoints (SA-49)
api_router.include_router(
    knowledge.router,
    prefix="/knowledge/documents",
    tags=["Knowledge Corpus Management"],
)

# Include RAG Q&A citations endpoints under /api/v1/rag (1.2_Librarian — SA-63)
api_router.include_router(
    rag.router,
    prefix="/rag",
    tags=["RAG Q&A (1.2_Librarian)"],
)

# Include Orientation Eligibility & Compatibility endpoints under /api/v1/orientation (SA-79)
api_router.include_router(
    orientation.router,
    prefix="/orientation",
    tags=["Orientation & Eligibility (SA-79)"],
)

# Include authenticated candidate pre-inscription endpoints (1.6_Registrar — SA-82)
api_router.include_router(
    preinscriptions.router,
    prefix="/preinscriptions",
    tags=["Pre-inscriptions (1.6_Registrar)"],
)

# Include interactive adaptive QCM session endpoints under /api/v1/qcm (1.6_Registrar — SA-87)
api_router.include_router(
    qcm.router,
    prefix="/qcm",
    tags=["QCM Sessions (1.6_Registrar)"],
)

# Include interview slot & appointment scheduling endpoints under /api/v1/appointments (SA-83)
api_router.include_router(
    appointments.router,
    prefix="/appointments",
    tags=["Appointments & Scheduling (2.1_Scheduler)"],
)

# Include NAU Responsable cockpit & 1-Page Brief endpoints under /api/v1/responsable (SA-80)
api_router.include_router(
    responsable.router,
    prefix="/responsable",
    tags=["Responsable Cockpit & 1-Page Briefs (SA-80)"],
)
