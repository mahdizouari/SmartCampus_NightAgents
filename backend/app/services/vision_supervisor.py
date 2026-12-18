"""VISION LangGraph Supervisor & Multi-Agent Orchestration Service (SA-69 / GitHub #73).

Implements the formal compiled LangGraph `StateGraph` supervisor for **VISION**
(front-office conversational orientation, eligibility, VLM transcript reading,
track recommendation, pre-inscription & QCM orchestration):

    START
      -> input_guardrail  (rules: prompt injection / out-of-corpus / off-topic)
          |-- [blocked] --> END
          `-- [passed]  --> listener_1_1 (dialect LID, Arabizi norm, confidence, intent, memory)
                              |-- [needs_reformulation (< 0.45)] --> output_guardrail --> END
                              `-- [confident] --> supervisor_router
                                                    |-- librarian_1_2   (LLM+RAG, any step)
                                                    |-- gatekeeper_1_3  (LLM+rules)
                                                    |-- reader_1_4      (VLM, auth-gated)
                                                    |-- advisor_1_5     (code+LLM)
                                                    |-- registrar_1_6   (LLM+DB, auth-gated)
                                                    `-- output_guardrail (1.1_Listener direct)
                                                          --> output_guardrail
                                                                --> persist_memory --> END

Non-negotiable SmartCampus AI (SC V3 & U6) invariants:
1. Local-first open-source model compatibility (Ollama / local vLLM / QLoRA — zero
   hardcoded external cloud API dependency; 100% offline/CI-safe fallback mode).
2. Human-in-the-Loop (HITL) admissions: no node, tool, or helper may transition a
   candidate to `ADMITTED`, `WAITLIST`, or `REJECTED`.
3. Strict VISION <-> JARVIS decoupling: zero imports or calls to scheduling/appointment
   or JARVIS modules; VISION communicates asynchronously solely by writing `OutboxEvent`
   rows to `core.outbox` on `PREINSCRIBED` (`"pre-inscription submitted"`) and
   `QCM_DONE` (`"qcm_completed"`).
4. Genuine LangGraph `interrupt()` + `Command(resume=...)` HITL checkpoints backed by
   `MemorySaver` (injectable `BaseCheckpointSaver` seam for `AsyncPostgresSaver` in Sprint 3).
"""

from __future__ import annotations

import inspect
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import is_candidate_role, resolve_actor_stage
from app.models.catalog import Program
from app.models.users import Candidate, CandidateProfile, OutboxEvent
from app.schemas.agent import (
    FORBIDDEN_AGENT_STATUSES,
    OUTBOX_EVENT_BY_STATUS,
    ActionGuardDecision,
    ActionGuardProtocol,
    AgentToolSpec,
    CampusScope,
    CandidateStatus,
    HitlInterruptSpec,
    OutboxHandoffSpec,
    SchoolCodeLower,
    SubAgentConfig,
    ToolCallRecord,
    ToolDispatcherProtocol,
    ToolExecutionContext,
    VisionAgentState,
    VisionTurnInput,
    VisionTurnOutput,
    assert_vision_status_transition_allowed,
)
from app.schemas.chat import (
    ActionPrompt,
    ChatCitation,
    ChatMessageRequest,
    ChatMessageResponse,
    CragStatus,
    VisionSubAgent,
)
from app.services.arabizi_normalizer import normalize_arabizi_to_french
from app.services.guardrail_service import (
    check_input_guardrail,
    check_output_guardrail,
)
from app.services.orientation_journey_service import (
    _POST_ORIENTATION_STATUSES,
    _VALID_JOURNEY_STATUSES,
    advance_orientation_journey,
    build_guest_session_patch,
    build_profile_state,
    extract_profile_facts_from_message,
    is_explicit_program_comparison,
)
from app.services.subagent_configs import DEFAULT_SUBAGENT_CONFIGS as DEFAULT_SUBAGENT_CONFIGS
from app.services.subagent_configs import (
    build_default_subagent_configs,
    format_subagent_prompt,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical LangGraph Node Identifiers
# ---------------------------------------------------------------------------

NODE_INPUT_GUARDRAIL = "input_guardrail"
NODE_LISTENER = "listener_1_1"
NODE_SUPERVISOR_ROUTER = "supervisor_router"
NODE_LIBRARIAN = "librarian_1_2"
NODE_GATEKEEPER = "gatekeeper_1_3"
NODE_READER = "reader_1_4"
NODE_ADVISOR = "advisor_1_5"
NODE_REGISTRAR = "registrar_1_6"
NODE_OUTPUT_GUARDRAIL = "output_guardrail"
NODE_PERSIST_MEMORY = "persist_memory"

VISION_GRAPH_NODES: tuple[str, ...] = (
    NODE_INPUT_GUARDRAIL,
    NODE_LISTENER,
    NODE_SUPERVISOR_ROUTER,
    NODE_LIBRARIAN,
    NODE_GATEKEEPER,
    NODE_READER,
    NODE_ADVISOR,
    NODE_REGISTRAR,
    NODE_OUTPUT_GUARDRAIL,
    NODE_PERSIST_MEMORY,
)

SUBAGENT_TO_NODE: dict[VisionSubAgent, str] = {
    "1.1_Listener": NODE_LISTENER,
    "1.2_Librarian": NODE_LIBRARIAN,
    "1.3_Gatekeeper": NODE_GATEKEEPER,
    "1.4_Reader": NODE_READER,
    "1.5_Advisor": NODE_ADVISOR,
    "1.6_Registrar": NODE_REGISTRAR,
}

NODE_TO_SUBAGENT: dict[str, VisionSubAgent] = {v: k for k, v in SUBAGENT_TO_NODE.items()}

# Forbidden tool-name fragments that could violate HITL admission governance.
_FORBIDDEN_TOOL_NAME_KEYWORDS: tuple[str, ...] = (
    "admit",
    "reject",
    "waitlist",
    "decide_admission",
    "sign_decision",
)

# Explicit cues distinguishing VLM/OCR transcript reading (1.4_Reader) from
# general pre-inscription form/document workflows (1.6_Registrar).
_READER_EXPLICIT_CUES: tuple[str, ...] = (
    "vlm",
    "confiance ocr",
    "extraction ocr",
    "extraire mes notes",
    "extraire les notes",
    "notes extraites",
    "lecture ocr",
    "scanner mon bulletin",
    "analyser mon bulletin",
    "استخراج الأعداد",
    "الأعداد المستخرجة",
    "مراجعة الأعداد",
    "استخراج النقاط",
)

# Custom node handler signature for Sprint 2 teammates (SA-74, SA-82, SA-84).
SubAgentHandler = Callable[
    [VisionAgentState, ToolExecutionContext, SubAgentConfig],
    Awaitable[dict[str, Any]],
]


# ---------------------------------------------------------------------------
# Built-In Baseline Action Guard (seam for SA-71 / Mehdi)
# ---------------------------------------------------------------------------


class DefaultActionGuard:
    """Baseline `ActionGuardProtocol` enforcing Give-or-Keep, anti-IDOR, and HITL locks."""

    async def authorize(
        self,
        tool: AgentToolSpec,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ActionGuardDecision:
        lower_name = tool.name.lower()
        if any(kw in lower_name for kw in _FORBIDDEN_TOOL_NAME_KEYWORDS):
            return ActionGuardDecision(
                allowed=False,
                reason=(
                    "HITL governance block: no agent tool may admit, waitlist, reject, "
                    "or sign an admission decision."
                ),
                audit_required=True,
            )

        for key in ("target_status", "status", "decision", "new_status"):
            raw_val = arguments.get(key)
            if isinstance(raw_val, str) and raw_val.upper() in FORBIDDEN_AGENT_STATUSES:
                return ActionGuardDecision(
                    allowed=False,
                    reason=(
                        f"HITL governance block: forbidden admission status '{raw_val}' "
                        f"(field '{key}') cannot be set by an agent."
                    ),
                    audit_required=True,
                )

        if tool.permission_level in {"AUTH_READ", "AUTH_STATE_CHANGE"} and (
            not context.is_authenticated
        ):
            return ActionGuardDecision(
                allowed=False,
                code="login_required",
                reason=(
                    "Give-or-Keep auth gate (login_required): authentication required "
                    "for this tool."
                ),
                action_prompt="AUTH_REQUIRED",
                audit_required=(tool.permission_level == "AUTH_STATE_CHANGE"),
            )

        if is_candidate_role(context.actor_role):
            if tool.permission_level != "PUBLIC_READ" and context.candidate_id is None:
                return ActionGuardDecision(
                    allowed=False,
                    reason=(
                        "Anti-IDOR violation: authenticated candidate context is missing a "
                        "bound candidate_id for a non-public tool."
                    ),
                    audit_required=True,
                )
            requested_candidate_id = arguments.get("candidate_id")
            if requested_candidate_id is not None and (
                context.candidate_id is None
                or str(requested_candidate_id) != str(context.candidate_id)
            ):
                return ActionGuardDecision(
                    allowed=False,
                    reason=(
                        "Anti-IDOR violation: candidates may only access their own "
                        "candidate dossier."
                    ),
                    audit_required=True,
                )

        return ActionGuardDecision(
            allowed=True,
            audit_required=(tool.permission_level == "AUTH_STATE_CHANGE"),
        )

    async def record_audit(
        self,
        tool: AgentToolSpec,
        record: ToolCallRecord,
        context: ToolExecutionContext,
    ) -> None:
        logger.info(
            "VISION tool audit: tool=%s sub_agent=%s status=%s role=%s session=%s",
            tool.name,
            record.sub_agent,
            record.status,
            context.actor_role,
            context.session_id,
        )


# ---------------------------------------------------------------------------
# Strict VISION -> JARVIS Outbox Handoff Helpers (`core.outbox`)
# ---------------------------------------------------------------------------


def build_outbox_handoff_spec(
    *,
    candidate_id: UUID,
    target_status: str,
    school_code: SchoolCodeLower,
    payload: dict[str, Any] | None = None,
) -> OutboxHandoffSpec:
    """Create a validated VISION -> JARVIS outbox specification for PREINSCRIBED / QCM_DONE.

    Raises:
        PermissionError: If `target_status` is a forbidden human-only admission decision.
        ValueError: If `target_status` is not an outbox-emitting milestone.
    """
    assert_vision_status_transition_allowed(target_status)

    event_type = OUTBOX_EVENT_BY_STATUS.get(target_status)
    if event_type is None:
        raise ValueError(
            f"Status '{target_status}' does not emit a VISION -> JARVIS outbox event. "
            f"Allowed outbox trigger statuses: {sorted(OUTBOX_EVENT_BY_STATUS)}."
        )

    enriched_payload = dict(payload or {})
    enriched_payload.setdefault("candidate_id", str(candidate_id))
    enriched_payload["school_code"] = school_code
    enriched_payload["target_status"] = target_status

    return OutboxHandoffSpec(
        event_type=event_type,
        aggregate_type="candidate",
        aggregate_id=candidate_id,
        target_status=target_status,  # type: ignore[arg-type]
        school_code=school_code,
        payload=enriched_payload,
    )


async def enqueue_jarvis_outbox_event(
    db: AsyncSession,
    spec: OutboxHandoffSpec,
    *,
    commit: bool = False,
) -> OutboxEvent:
    """Persist an asynchronous `OutboxEvent` into `core.outbox` for JARVIS workers.

    VISION never invokes JARVIS directly. Leaving `commit=False` by default allows
    `1.6_Registrar` (`SA-82` / `SA-88`) to commit `core` + `<school>.dossiers` +
    `core.outbox` inside a single atomic PostgreSQL transaction.
    """
    assert_vision_status_transition_allowed(spec.target_status)

    outbox_row = OutboxEvent(
        event_type=spec.event_type,
        aggregate_type=spec.aggregate_type,
        aggregate_id=spec.aggregate_id,
        payload={
            **spec.payload,
            "school_code": spec.school_code,
            "target_status": spec.target_status,
        },
    )
    db.add(outbox_row)
    await db.flush()
    if commit:
        await db.commit()
    return outbox_row


# ---------------------------------------------------------------------------
# HITL Checkpoint Subgraph State (Real LangGraph interrupt() / Command(resume))
# ---------------------------------------------------------------------------


class _HitlCheckpointState(VisionAgentState, total=False):
    """State for the dedicated LangGraph `interrupt()` HITL confirmation subgraph."""

    interrupt_spec: dict[str, Any]
    human_response: dict[str, Any] | None
    checkpoint_status: str
    checkpoint_approved: bool


def _build_hitl_checkpoint_graph(checkpointer: BaseCheckpointSaver) -> Any:
    """Compile a genuine LangGraph HITL interrupt/resume checkpoint graph."""

    async def await_human_confirmation(state: _HitlCheckpointState) -> dict[str, Any]:
        spec = state.get("interrupt_spec") or {}
        # Real LangGraph interrupt(): suspends execution and persists checkpoint under thread_id
        human_response = interrupt(spec)
        return {
            "human_response": human_response if isinstance(human_response, dict) else {
                "value": human_response
            },
            "checkpoint_status": "RESUMED",
        }

    async def apply_human_confirmation(state: _HitlCheckpointState) -> dict[str, Any]:
        response = state.get("human_response") or {}
        spec = state.get("interrupt_spec") or {}
        reason = spec.get("reason")
        proposed_status = response.get("target_status")
        if isinstance(proposed_status, str):
            assert_vision_status_transition_allowed(
                proposed_status,
                current_status=state.get("candidate_status"),
                require_current_status=True,
            )

        approved = bool(response.get("confirmed", response.get("approved", False)))
        requires_inpdp_consent = (
            reason == "CONSENT_AND_SUBMIT" or proposed_status == "PREINSCRIBED"
        )
        if requires_inpdp_consent and response.get("consent_granted") is not True:
            approved = False

        updates: dict[str, Any] = {
            "checkpoint_approved": approved,
            "checkpoint_status": "CONFIRMED" if approved else "DECLINED",
            "hitl_resume_payload": response,
            "outbox_events": [],
        }
        if isinstance(proposed_status, str) and approved:
            updates["candidate_status"] = proposed_status
            if (
                proposed_status in OUTBOX_EVENT_BY_STATUS
                and response.get("candidate_id")
                and response.get("school_code")
            ):
                handoff = build_outbox_handoff_spec(
                    candidate_id=UUID(str(response["candidate_id"])),
                    target_status=proposed_status,
                    school_code=response["school_code"],
                    payload=dict(response.get("outbox_payload") or {}),
                )
                updates["outbox_events"] = [handoff.model_dump(mode="json")]
        return updates

    builder: StateGraph = StateGraph(_HitlCheckpointState)
    builder.add_node("await_human_confirmation", await_human_confirmation)
    builder.add_node("apply_human_confirmation", apply_human_confirmation)
    builder.add_edge(START, "await_human_confirmation")
    builder.add_edge("await_human_confirmation", "apply_human_confirmation")
    builder.add_edge("apply_human_confirmation", END)
    return builder.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# Helper Utilities
# ---------------------------------------------------------------------------


def _serialize_turn(turn: Any) -> dict[str, Any]:
    role = getattr(turn, "role", None) or (turn.get("role") if isinstance(turn, dict) else "user")
    content = getattr(turn, "content", None) or (
        turn.get("content") if isinstance(turn, dict) else ""
    )
    ts = getattr(turn, "timestamp", None) or (
        turn.get("timestamp") if isinstance(turn, dict) else None
    )
    data: dict[str, Any] = {"role": str(role), "content": str(content)}
    if ts is not None:
        data["timestamp"] = ts
    return data


def _append_visited(state: VisionAgentState, node_name: str) -> list[str]:
    visited = list(state.get("nodes_visited") or [])
    visited.append(node_name)
    return visited


def _should_route_to_reader(text: str, current_intent: str) -> bool:
    """Detect explicit VLM/OCR transcript reading turns without breaking Registrar intents."""
    lower = text.lower()
    if any(k in lower for k in ("préinscription", "preinscription", "admission", "dossier")):
        return False
    if current_intent == "TRANSCRIPT_OCR_EXTRACTION":
        return True
    return any(cue in lower for cue in _READER_EXPLICIT_CUES)


_VALID_HITL_REASONS: frozenset[str] = frozenset(
    {
        "AUTH_REQUIRED",
        "RELEVE_CONFIRMATION",
        "CONSENT_AND_SUBMIT",
        "RH_MISMATCH_ESCALATION",
    }
)
_VALID_ACTION_PROMPTS: frozenset[str] = frozenset(
    {
        "AUTH_REQUIRED",
        "UPLOAD_RELEVE",
        "BOOK_SLOT",
        "CONFIRM_SHORTLIST",
    }
)


def _resolve_identity_and_scope(turn_input: VisionTurnInput) -> tuple[str, str, str]:
    """Return `(resolved_session_id, memory_scope_key, resolved_thread_id)` strictly by auth scope.

    Prevents cross-user IDOR/history/checkpoint poisoning between anonymous guests,
    authenticated students (`candidate:<candidate_id>`), and authenticated staff
    (`account:<account_id>`).
    """
    payload = turn_input.payload
    if turn_input.is_authenticated:
        if turn_input.candidate_id:
            cand_str = str(turn_input.candidate_id)
            resolved_session_id = cand_str
            memory_scope_key = f"candidate:{cand_str}"
        else:
            acct_str = (
                str(turn_input.account_id)
                if turn_input.account_id
                else (turn_input.session_id or payload.session_id or str(uuid4()))
            )
            resolved_session_id = acct_str
            memory_scope_key = f"account:{acct_str}"
    else:
        resolved_session_id = turn_input.session_id or payload.session_id or str(uuid4())
        memory_scope_key = f"guest:{resolved_session_id}"

    resolved_thread_id = turn_input.thread_id or f"vision:{memory_scope_key}"
    return resolved_session_id, memory_scope_key, resolved_thread_id


def _normalize_langgraph_interrupt_spec(
    raw_interrupt: Any,
    *,
    sub_agent: VisionSubAgent,
    fallback_action_prompt: ActionPrompt | None = None,
) -> HitlInterruptSpec:
    """Normalize a LangGraph `Interrupt` from a custom handler into `HitlInterruptSpec`."""
    intr_val = getattr(raw_interrupt, "value", raw_interrupt)
    default_prompt = (
        "Votre confirmation explicite est requise avant de poursuivre cette étape."
    )
    default_reason = (
        "RELEVE_CONFIRMATION" if sub_agent == "1.4_Reader" else "CONSENT_AND_SUBMIT"
    )

    if isinstance(intr_val, HitlInterruptSpec):
        if not intr_val.prompt_message.strip():
            return intr_val.model_copy(update={"prompt_message": default_prompt})
        return intr_val

    if isinstance(intr_val, dict):
        try:
            validated = HitlInterruptSpec.model_validate(intr_val)
            if not validated.prompt_message.strip():
                return validated.model_copy(update={"prompt_message": default_prompt})
            return validated
        except Exception:
            pass
        raw_reason = str(intr_val.get("reason") or "")
        reason = raw_reason if raw_reason in _VALID_HITL_REASONS else default_reason
        raw_sub = intr_val.get("sub_agent")
        resolved_sub: VisionSubAgent = (
            raw_sub if raw_sub in SUBAGENT_TO_NODE else sub_agent
        )
        prompt_msg = str(
            intr_val.get("prompt_message")
            or intr_val.get("message")
            or intr_val.get("prompt")
            or ""
        ).strip() or default_prompt
        raw_action = intr_val.get("action_prompt")
        action_prompt: ActionPrompt | None = (
            raw_action
            if isinstance(raw_action, str) and raw_action in _VALID_ACTION_PROMPTS
            else fallback_action_prompt
        )
        req_fields_raw = intr_val.get("required_confirmation_fields")
        req_fields = (
            [str(f) for f in req_fields_raw]
            if isinstance(req_fields_raw, (list, tuple))
            else []
        )
        nested_payload = intr_val.get("payload")
        payload_dict = dict(nested_payload) if isinstance(nested_payload, dict) else dict(intr_val)
        return HitlInterruptSpec(
            reason=reason,  # type: ignore[arg-type]
            sub_agent=resolved_sub,
            prompt_message=prompt_msg,
            action_prompt=action_prompt,
            required_confirmation_fields=req_fields,
            payload=payload_dict,
        )

    prompt_text = str(intr_val).strip() if intr_val is not None else ""
    return HitlInterruptSpec(
        reason=default_reason,  # type: ignore[arg-type]
        sub_agent=sub_agent,
        prompt_message=prompt_text or default_prompt,
        action_prompt=fallback_action_prompt,
        required_confirmation_fields=[],
        payload={"raw_interrupt": intr_val} if intr_val is not None else {},
    )


def _derive_next_candidate_status(
    current_status: CandidateStatus,
    *,
    is_authenticated: bool,
    sub_agent: VisionSubAgent,
    intent: str,
) -> CandidateStatus:
    """Compute a safe, HITL-compliant candidate status update for the current VISION turn."""
    candidate_next: CandidateStatus = current_status
    if is_authenticated and current_status == "ANONYMOUS":
        candidate_next = "AUTHENTICATED"
    elif not is_authenticated and current_status == "ANONYMOUS" and sub_agent in {
        "1.2_Librarian",
        "1.3_Gatekeeper",
        "1.5_Advisor",
    }:
        candidate_next = "PROFILING"
    elif intent == "TRACK_RECOMMENDATION" and current_status in {"ANONYMOUS", "PROFILING"}:
        candidate_next = "PROFILING"

    assert_vision_status_transition_allowed(candidate_next, current_status=current_status)
    return candidate_next


# ---------------------------------------------------------------------------
# VISION LangGraph Supervisor
# ---------------------------------------------------------------------------


_SCHOOL_MENTION_PATTERNS: tuple[tuple[CampusScope, re.Pattern[str]], ...] = (
    (
        "IIT",
        re.compile(
            r"(\biit\b|institut\s+international\s+de\s+technologie|المعهد\s+الدولي\s+للتكنولوجيا)",
            re.IGNORECASE,
        ),
    ),
    (
        "ISB",
        re.compile(
            r"(\bisb\b|international\s+school\s+of\s+business|مدرسة\s+الأعمال\s+الدولية)",
            re.IGNORECASE,
        ),
    ),
    (
        "ISA",
        re.compile(
            r"(\bisa\b|institut\s+sup[ée]rieur\s+d['’]architecture|معهد\s+العمارة)",
            re.IGNORECASE,
        ),
    ),
)


def _infer_explicit_school_scope(message: str, current_scope: CampusScope) -> CampusScope:
    """Narrow ``campus_scope='all'`` when the message explicitly targets IIT or ISB.

    Note: ISA's official architecture pages (e.g. ``architecture-2.md`` with official ISA fees)
    are currently hosted under ``school='iit'`` in ``core.documents``, so explicit ``ISA``
    mentions stay on ``'all'`` to avoid filtering out official ISA passages.
    """
    if current_scope != "all":
        return current_scope
    matched = [code for code, pattern in _SCHOOL_MENTION_PATTERNS if pattern.search(message)]
    if len(matched) == 1 and matched[0] in {"IIT", "ISB"}:
        return matched[0]
    return current_scope


_PROGRAM_CATALOG_LISTING_RE = re.compile(
    r"(fili[èe]res?|cycles?|formations?|programmes?|sp[ée]cialit[ée]s?|"
    r"chfama|chfamma|famechi|fammachi|\bfama\b|tarali|quelles?\s+sont|"
    r"quels?\s+sont|\bliste\b|\btoutes\b|\bing\b|ing[ée]nieur)",
    re.IGNORECASE,
)
_ENGINEERING_TERM_RE = re.compile(
    r"(\bcycle\s+ing\b|\bing\b|ing[ée]nieur|g[ée]nie\s+info|glid|arsi|sdia)",
    re.IGNORECASE,
)


def _is_program_catalog_listing_query(text: str) -> bool:
    """Return True when the user asks what programs, cycles, or filières exist."""
    return bool(_PROGRAM_CATALOG_LISTING_RE.search(text or ""))


def _infer_catalog_school_scope(message: str, current_scope: CampusScope) -> CampusScope:
    """Resolve explicit school mention (IIT, ISB, or ISA) for PostgreSQL catalog lookup."""
    if current_scope != "all":
        return current_scope
    matched = [code for code, pattern in _SCHOOL_MENTION_PATTERNS if pattern.search(message)]
    if len(matched) == 1 and matched[0] in {"IIT", "ISB", "ISA"}:
        return matched[0]  # type: ignore[return-value]
    return current_scope


async def _load_school_catalog_fallback_chunks(
    db_session: AsyncSession | None,
    *,
    campus_scope: CampusScope,
    user_message: str = "",
) -> list[dict[str, Any]]:
    """Hydrate active PostgreSQL ``core.program`` rows for IIT, ISB, ISA, or all."""
    if db_session is None:
        return []
    scopes: tuple[CampusScope, ...] = (
        ("IIT", "ISB", "ISA") if campus_scope == "all" else (campus_scope,)
    )
    execute_fn = getattr(db_session, "execute", None)
    if not callable(execute_fn):
        return []

    chunks: list[dict[str, Any]] = []
    school_names = {
        "IIT": "IIT (Institut International de Technologie)",
        "ISB": "ISB (International School of Business)",
        "ISA": "ISA (International School of Architecture)",
    }
    for scope in scopes:
        try:
            maybe_res = execute_fn(
                select(Program)
                .where(
                    Program.school_code == scope.lower(),
                    Program.is_active.is_(True),
                )
                .order_by(Program.code)
            )
            if not inspect.isawaitable(maybe_res):
                continue
            res = await maybe_res
            scalars = res.scalars()
            rows = list(scalars.all()) if scalars is not None else []
        except Exception:
            continue

        programs = [row for row in rows if isinstance(row, Program)]
        if not programs:
            continue

        school_label = school_names.get(scope, scope)
        lines = [
            f"Formations officielles actives à {school_label} (Groupe NAU Sfax) "
            "(ne cite aucun code technique brut dans ta réponse) :"
        ]
        if scope == "IIT":
            lines.append(
                "Note officielle IIT (Institut International de Technologie — Sfax) : "
                "le Cycle Ingénieur Génie Informatique inclut les spécialités GLID "
                "(Génie Logiciel et Informatique Décisionnelle), ARSI (Administration "
                "Réseaux et Sécurité Informatique) et SDIA (Science des Données et IA)."
            )
        if scope in {"ISB", "ISA"} and _ENGINEERING_TERM_RE.search(user_message):
            lines.append(
                f"IMPORTANT — Limite institutionnelle : {school_label} ne propose PAS de "
                "Cycle Ingénieur ni de Génie Informatique. Les Cycles Ingénieur sont proposés "
                "uniquement par l'IIT (Institut International de Technologie)."
            )
        for prog in programs:
            desc = f" — {prog.description.strip()}" if prog.description else ""
            lines.append(
                f"- {prog.title} ({prog.code}, {prog.degree_level}, "
                f"{prog.duration_years} ans){desc}"
            )
        content = "\n".join(lines)
        chunks.append(
            {
                "id": f"catalog-{scope.lower()}",
                "chunk_id": f"catalog-{scope.lower()}-programs",
                "document_id": str(programs[0].id),
                "documentTitle": f"Catalogue officiel NAU — {school_label}",
                "source_document": f"Catalogue officiel NAU ({scope})",
                "school": scope,
                "school_code": scope.lower(),
                "section": "Formations actives",
                "section_ref": "core.program",
                "snippet": content,
                "content": content,
                "relevance_score": 0.95,
            }
        )
    return chunks


class VisionSupervisor:
    """Compiled LangGraph `StateGraph` supervisor for SmartCampus AI VISION (SA-69).

    Coordinates all 6 VISION sub-agents (`1.1_Listener` .. `1.6_Registrar`) bracketed
    by deterministic `input_guardrail` and `output_guardrail` nodes, backed by an
    injectable LangGraph checkpointer (`MemorySaver` default; `AsyncPostgresSaver`
    ready for Sprint 3) and clean extension seams for `SA-70`, `SA-71`, `SA-73`,
    `SA-74`, and `SA-75`.
    """

    def __init__(
        self,
        *,
        checkpointer: BaseCheckpointSaver | None = None,
        subagent_configs: dict[VisionSubAgent, SubAgentConfig] | None = None,
        tool_dispatcher: ToolDispatcherProtocol | None = None,
        action_guard: ActionGuardProtocol | None = None,
        auto_select_tools: bool = True,
        max_active_hitl_threads: int = 256,
    ) -> None:
        if max_active_hitl_threads < 1:
            raise ValueError("max_active_hitl_threads must be >= 1.")
        self.checkpointer: BaseCheckpointSaver = checkpointer or MemorySaver()
        self._max_active_hitl_threads: int = max_active_hitl_threads
        self._active_hitl_threads: OrderedDict[str, float] = OrderedDict()
        self._subagent_configs: dict[VisionSubAgent, SubAgentConfig] = (
            dict(subagent_configs)
            if subagent_configs is not None
            else build_default_subagent_configs()
        )
        self._subagent_handlers: dict[VisionSubAgent, SubAgentHandler] = {}
        self.tool_dispatcher: ToolDispatcherProtocol | None = tool_dispatcher
        self.action_guard: ActionGuardProtocol = action_guard or DefaultActionGuard()
        self.auto_select_tools: bool = auto_select_tools

        self.compiled_graph = self._compile_supervisor_graph()
        self.hitl_checkpoint_graph = _build_hitl_checkpoint_graph(self.checkpointer)

    @staticmethod
    def _hitl_thread_id(thread_id: str) -> str:
        """Return dedicated `vision_hitl:` namespace so HITL pauses never collide with chats."""
        prefix = "vision_hitl:"
        return thread_id if thread_id.startswith(prefix) else f"{prefix}{thread_id}"

    async def _prune_memory_checkpoint(self, thread_id: str) -> None:
        """Delete an in-process `MemorySaver` thread checkpoint to prevent unbounded RAM growth."""
        if not isinstance(self.checkpointer, MemorySaver):
            return
        try:
            if hasattr(self.checkpointer, "adelete_thread"):
                await self.checkpointer.adelete_thread(thread_id)
            elif hasattr(self.checkpointer, "delete_thread"):
                self.checkpointer.delete_thread(thread_id)
        except Exception as exc:
            logger.debug("Unable to prune MemorySaver checkpoint for %s: %s", thread_id, exc)

    async def _track_active_hitl_thread(self, checkpoint_thread_id: str) -> None:
        """Track a paused HITL thread and evict oldest threads beyond `max_active_hitl_threads`."""
        if checkpoint_thread_id in self._active_hitl_threads:
            self._active_hitl_threads.move_to_end(checkpoint_thread_id)
        self._active_hitl_threads[checkpoint_thread_id] = time.monotonic()
        while len(self._active_hitl_threads) > self._max_active_hitl_threads:
            evicted_tid, _ = self._active_hitl_threads.popitem(last=False)
            await self._prune_memory_checkpoint(evicted_tid)

    async def _release_hitl_thread(self, checkpoint_thread_id: str) -> None:
        """Remove a finished thread from active HITL tracking and prune MemorySaver."""
        self._active_hitl_threads.pop(checkpoint_thread_id, None)
        await self._prune_memory_checkpoint(checkpoint_thread_id)

    # ── Extension Seams (SA-70, SA-71, SA-73, SA-74, SA-75) ──────────────────

    def get_subagent_config(self, sub_agent: VisionSubAgent) -> SubAgentConfig:
        """Return the active `SubAgentConfig` for a VISION sub-agent."""
        return self._subagent_configs[sub_agent]

    def list_subagent_configs(self) -> dict[VisionSubAgent, SubAgentConfig]:
        """Return a shallow copy of all 6 VISION sub-agent configurations."""
        return dict(self._subagent_configs)

    def register_subagent_configs(
        self,
        configs: dict[VisionSubAgent, SubAgentConfig],
    ) -> None:
        """Register or override sub-agent prompts/tool allowlists (SA-75 hook)."""
        for sub_agent, cfg in configs.items():
            if cfg.sub_agent != sub_agent:
                raise ValueError(
                    f"SubAgentConfig key mismatch: key='{sub_agent}' vs cfg='{cfg.sub_agent}'."
                )
            self._subagent_configs[sub_agent] = cfg

    def register_subagent_handler(
        self,
        sub_agent: VisionSubAgent,
        handler: SubAgentHandler,
    ) -> None:
        """Register a custom async handler for a specialized sub-agent node (SA-74 / SA-82 hook)."""
        self._subagent_handlers[sub_agent] = handler

    def set_tool_dispatcher(self, dispatcher: ToolDispatcherProtocol | None) -> None:
        """Attach a `ToolDispatcherProtocol` implementation (SA-70 hook)."""
        self.tool_dispatcher = dispatcher

    def set_action_guard(self, guard: ActionGuardProtocol) -> None:
        """Attach an `ActionGuardProtocol` security/audit wrapper (SA-71 hook)."""
        self.action_guard = guard

    def get_graph_topology(self) -> dict[str, Any]:
        """Return the real compiled LangGraph nodes and directed edges for inspection."""
        graph_repr = self.compiled_graph.get_graph()
        return {
            "nodes": sorted(graph_repr.nodes.keys()),
            "edges": [
                {
                    "source": edge.source,
                    "target": edge.target,
                    "conditional": bool(edge.conditional),
                }
                for edge in graph_repr.edges
            ],
        }

    # ── Graph Compilation ────────────────────────────────────────────────────

    def _compile_supervisor_graph(self) -> Any:
        builder: StateGraph = StateGraph(VisionAgentState)

        builder.add_node(NODE_INPUT_GUARDRAIL, self._node_input_guardrail)
        builder.add_node(NODE_LISTENER, self._node_listener_1_1)
        builder.add_node(NODE_SUPERVISOR_ROUTER, self._node_supervisor_router)
        builder.add_node(NODE_LIBRARIAN, self._make_subagent_node("1.2_Librarian", NODE_LIBRARIAN))
        builder.add_node(
            NODE_GATEKEEPER, self._make_subagent_node("1.3_Gatekeeper", NODE_GATEKEEPER)
        )
        builder.add_node(NODE_READER, self._make_subagent_node("1.4_Reader", NODE_READER))
        builder.add_node(NODE_ADVISOR, self._make_subagent_node("1.5_Advisor", NODE_ADVISOR))
        builder.add_node(NODE_REGISTRAR, self._make_subagent_node("1.6_Registrar", NODE_REGISTRAR))
        builder.add_node(NODE_OUTPUT_GUARDRAIL, self._node_output_guardrail)
        builder.add_node(NODE_PERSIST_MEMORY, self._node_persist_memory)

        builder.add_edge(START, NODE_INPUT_GUARDRAIL)

        builder.add_conditional_edges(
            NODE_INPUT_GUARDRAIL,
            self._route_after_input_guardrail,
            {
                END: END,
                NODE_LISTENER: NODE_LISTENER,
            },
        )

        builder.add_conditional_edges(
            NODE_LISTENER,
            self._route_after_listener,
            {
                NODE_OUTPUT_GUARDRAIL: NODE_OUTPUT_GUARDRAIL,
                NODE_SUPERVISOR_ROUTER: NODE_SUPERVISOR_ROUTER,
            },
        )

        builder.add_conditional_edges(
            NODE_SUPERVISOR_ROUTER,
            self._route_after_supervisor,
            {
                NODE_LIBRARIAN: NODE_LIBRARIAN,
                NODE_GATEKEEPER: NODE_GATEKEEPER,
                NODE_READER: NODE_READER,
                NODE_ADVISOR: NODE_ADVISOR,
                NODE_REGISTRAR: NODE_REGISTRAR,
                NODE_OUTPUT_GUARDRAIL: NODE_OUTPUT_GUARDRAIL,
            },
        )

        for sub_node in (
            NODE_LIBRARIAN,
            NODE_GATEKEEPER,
            NODE_READER,
            NODE_ADVISOR,
            NODE_REGISTRAR,
        ):
            builder.add_edge(sub_node, NODE_OUTPUT_GUARDRAIL)

        builder.add_conditional_edges(
            NODE_OUTPUT_GUARDRAIL,
            self._route_after_output_guardrail,
            {
                END: END,
                NODE_PERSIST_MEMORY: NODE_PERSIST_MEMORY,
            },
        )

        builder.add_edge(NODE_PERSIST_MEMORY, END)
        return builder.compile(checkpointer=self.checkpointer)

    # ── Conditional Edge Functions ───────────────────────────────────────────

    @staticmethod
    def _route_after_input_guardrail(state: VisionAgentState) -> str:
        if state.get("input_blocked"):
            return END
        return NODE_LISTENER

    @staticmethod
    def _route_after_listener(state: VisionAgentState) -> str:
        if state.get("needs_reformulation"):
            return NODE_OUTPUT_GUARDRAIL
        return NODE_SUPERVISOR_ROUTER

    @staticmethod
    def _route_after_supervisor(state: VisionAgentState) -> str:
        routed = state.get("routed_node")
        if routed in {
            NODE_LIBRARIAN,
            NODE_GATEKEEPER,
            NODE_READER,
            NODE_ADVISOR,
            NODE_REGISTRAR,
            NODE_OUTPUT_GUARDRAIL,
        }:
            return routed
        return NODE_OUTPUT_GUARDRAIL

    @staticmethod
    def _route_after_output_guardrail(state: VisionAgentState) -> str:
        if state.get("needs_reformulation"):
            return END
        return NODE_PERSIST_MEMORY

    # ── Runtime Helpers ──────────────────────────────────────────────────────

    def _build_tool_context(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> ToolExecutionContext:
        configurable = config.get("configurable") or {}
        effective_scope = _infer_explicit_school_scope(
            str(state.get("user_message") or ""),
            state.get("campus_scope", "all"),
        )
        return ToolExecutionContext(
            session_id=str(state.get("session_id") or ""),
            candidate_id=state.get("candidate_id"),
            account_id=state.get("account_id"),
            is_authenticated=bool(state.get("is_authenticated", False)),
            actor_role=state.get("actor_role", "guest"),
            campus_scope=effective_scope,
            school_scope=state.get("school_scope"),
            candidate_status=state.get("candidate_status", "ANONYMOUS"),
            case_owner=str(state.get("case_owner") or "JARVIS"),
            db=configurable.get("db"),
            redis=configurable.get("redis_client"),
        )

    async def _run_subagent_tools(
        self,
        *,
        sub_agent: VisionSubAgent,
        state: VisionAgentState,
        context: ToolExecutionContext,
        config: RunnableConfig,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], ActionPrompt | None, dict[str, Any]]:
        """Run explicit or dynamically selected sub-agent tools through ActionGuard + Dispatcher."""
        import app.services.llm_service as llm_mod

        configurable = config.get("configurable") or {}
        dispatcher: ToolDispatcherProtocol | None = (
            configurable.get("tool_dispatcher") or self.tool_dispatcher
        )
        guard: ActionGuardProtocol = configurable.get("action_guard") or self.action_guard
        requested_tools: list[dict[str, Any]] = list(configurable.get("requested_tool_calls") or [])
        rag_tool_meta: dict[str, Any] = {
            "executed": False,
            "crag_status": None,
            "has_grounding": None,
        }

        if dispatcher is None:
            return [], [], None, rag_tool_meta

        sub_cfg = self.get_subagent_config(sub_agent)
        req_payload: ChatMessageRequest | None = configurable.get("request_payload")
        user_message = str(state.get("user_message") or "")
        is_no_rag_turn = llm_mod.is_no_rag_conversational_turn(user_message)

        # Bounded Control Loop (M. Taoufik BDR vs BDV): execute run_bounded_control_loop
        # when AGENT_BDR_FIRST_ROUTING=True and no explicit requested_tool_calls were passed.
        if (
            not requested_tools
            and self.auto_select_tools
            and not is_no_rag_turn
            and not state.get("needs_reformulation")
            and not state.get("input_blocked")
            and not (
                sub_agent == "1.2_Librarian"
                and req_payload is not None
                and bool(req_payload.context_chunks)
            )
            and settings.AGENT_BDR_FIRST_ROUTING
            and hasattr(dispatcher, "run_bounded_control_loop")
        ):
            try:
                from app.services.agent_tools_service import is_empty_tool_result_data

                loop_res = await dispatcher.run_bounded_control_loop(  # type: ignore[attr-defined]
                    sub_agent=sub_agent,
                    message=user_message,
                    intent=str(state.get("intent") or "GENERAL_ORIENTATION"),
                    campus_scope=context.campus_scope,
                    context=context,
                    declared_facts=state.get("declared_facts"),
                    allowed_tools=sub_cfg.allowed_tools,
                    action_guard=guard,
                )
                loop_records = [rec.model_dump() for rec in loop_res.records]
                loop_chunks: list[dict[str, Any]] = []
                loop_gate_prompt: ActionPrompt | None = None
                rag_tool_meta["control_loop_iterations"] = loop_res.iterations_executed
                rag_tool_meta["data_sources_used"] = list(loop_res.data_sources_used)

                for rec, exec_result in zip(loop_res.records, loop_res.results, strict=False):
                    if rec.status == "BLOCKED_AUTH" and loop_gate_prompt is None:
                        loop_gate_prompt = "AUTH_REQUIRED"
                    if not exec_result.ok:
                        continue
                    if loop_gate_prompt is None and exec_result.action_prompt is not None:
                        loop_gate_prompt = exec_result.action_prompt
                    if rec.tool_name == "rag_hybrid_search_tool" and isinstance(
                        exec_result.data, dict
                    ):
                        rag_tool_meta["executed"] = True
                        rag_tool_meta["crag_status"] = exec_result.data.get("crag_status")
                        rag_tool_meta["has_grounding"] = exec_result.data.get("has_grounding")
                        loop_chunks.extend(cit.model_dump() for cit in exec_result.citations)
                        continue
                    loop_chunks.extend(cit.model_dump() for cit in exec_result.citations)
                    if (
                        not exec_result.citations
                        and exec_result.data is not None
                        and not is_empty_tool_result_data(exec_result.data)
                    ):
                        source_label = (
                            exec_result.source_attribution
                            or rec.source_attribution
                            or "Catalogue PostgreSQL NAU"
                        )
                        loop_chunks.append(
                            {
                                "id": f"tool-{rec.tool_name}",
                                "documentTitle": source_label,
                                "source_document": source_label,
                                "snippet": str(exec_result.data)[:500],
                                "chunk_id": f"tool-{rec.tool_name}",
                            }
                        )
                return loop_records, loop_chunks, loop_gate_prompt, rag_tool_meta
            except Exception as exc:
                logger.warning(
                    "Bounded control loop failed for %s (%s); falling back to SA-70.",
                    sub_agent,
                    exc,
                )

        # SA-70: Dynamic tool selection when no explicit requested_tool_calls were passed
        if (
            not requested_tools
            and self.auto_select_tools
            and not is_no_rag_turn
            and not state.get("needs_reformulation")
            and not state.get("input_blocked")
            and not (
                sub_agent == "1.2_Librarian"
                and req_payload is not None
                and bool(req_payload.context_chunks)
            )
            and hasattr(dispatcher, "select_tools_with_llm")
        ):
            try:
                selected = await dispatcher.select_tools_with_llm(  # type: ignore[attr-defined]
                    sub_agent=sub_agent,
                    message=user_message,
                    intent=str(state.get("intent") or "GENERAL_ORIENTATION"),
                    campus_scope=context.campus_scope,
                    declared_facts=state.get("declared_facts"),
                    context=context,
                    allowed_tools=sub_cfg.allowed_tools,
                )
                requested_tools = [
                    {
                        "tool_name": item.tool_name,
                        "arguments": dict(item.arguments),
                    }
                    for item in selected
                ]
            except Exception as exc:
                logger.warning("Dynamic SA-70 tool selection failed for %s: %s", sub_agent, exc)

        if not requested_tools:
            return [], [], None, rag_tool_meta

        available = {spec.name: spec for spec in dispatcher.list_tools_for_subagent(sub_agent)}

        records: list[dict[str, Any]] = []
        collected_chunks: list[dict[str, Any]] = []
        gate_action_prompt: ActionPrompt | None = None

        for call_req in requested_tools:
            tool_name = str(call_req.get("tool_name") or "")
            tool_args = dict(call_req.get("arguments") or {})
            spec = available.get(tool_name)

            if spec is None or tool_name not in sub_cfg.allowed_tools:
                rec = ToolCallRecord(
                    tool_name=tool_name or "unknown",
                    sub_agent=sub_agent,
                    permission_level=spec.permission_level if spec is not None else "PUBLIC_READ",
                    arguments=tool_args,
                    status="BLOCKED_RBAC",
                    error=f"Tool '{tool_name}' is not allowed for sub-agent '{sub_agent}'.",
                    source_attribution=spec.source_attribution if spec is not None else None,
                )
                records.append(rec.model_dump())
                safe_name = tool_name[:100] if len(tool_name) >= 2 else "unknown_tool"
                audit_spec = spec or AgentToolSpec(
                    name=safe_name,
                    description="Blocked unauthorized or unregistered tool invocation attempt.",
                    allowed_sub_agents=(sub_agent,),
                    permission_level="PUBLIC_READ",
                )
                await guard.record_audit(audit_spec, rec, context)
                continue

            t0 = time.perf_counter_ns()
            decision = await guard.authorize(spec, tool_args, context)
            if not decision.allowed:
                block_status: str = (
                    "BLOCKED_AUTH"
                    if (
                        decision.action_prompt == "AUTH_REQUIRED"
                        or decision.code == "login_required"
                    )
                    else (
                        "BLOCKED_HITL"
                        if (
                            decision.code == "hitl_admission_forbidden"
                            or (decision.reason and "HITL" in decision.reason)
                        )
                        else "BLOCKED_RBAC"
                    )
                )
                rec = ToolCallRecord(
                    tool_name=spec.name,
                    sub_agent=sub_agent,
                    permission_level=spec.permission_level,
                    arguments=tool_args,
                    status=block_status,  # type: ignore[arg-type]
                    error=decision.reason,
                    source_attribution=spec.source_attribution,
                )
                records.append(rec.model_dump())
                if decision.audit_required:
                    await guard.record_audit(spec, rec, context)
                if decision.action_prompt is not None:
                    gate_action_prompt = decision.action_prompt
                continue

            exec_result = await dispatcher.dispatch(sub_agent, spec.name, tool_args, context)
            elapsed = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))
            rec = ToolCallRecord(
                tool_name=spec.name,
                sub_agent=sub_agent,
                permission_level=spec.permission_level,
                arguments=tool_args,
                status="EXECUTED" if exec_result.ok else "ERROR",
                result_summary=(
                    str(exec_result.data)[:240] if exec_result.data is not None else None
                ),
                source_attribution=exec_result.source_attribution or spec.source_attribution,
                latency_ms=elapsed,
                error=exec_result.error,
            )
            records.append(rec.model_dump())
            if decision.audit_required:
                await guard.record_audit(spec, rec, context)

            if exec_result.ok:
                if gate_action_prompt is None and exec_result.action_prompt is not None:
                    gate_action_prompt = exec_result.action_prompt
                if spec.name == "rag_hybrid_search_tool" and isinstance(exec_result.data, dict):
                    rag_tool_meta["executed"] = True
                    rag_tool_meta["crag_status"] = exec_result.data.get("crag_status")
                    rag_tool_meta["has_grounding"] = exec_result.data.get("has_grounding")
                    for cit in exec_result.citations:
                        collected_chunks.append(cit.model_dump())
                    continue
                for cit in exec_result.citations:
                    collected_chunks.append(cit.model_dump())
                if not exec_result.citations and exec_result.data is not None:
                    from app.services.agent_tools_service import is_empty_tool_result_data

                    if not is_empty_tool_result_data(exec_result.data):
                        collected_chunks.append(
                            {
                                "id": f"tool-{spec.name}",
                                "documentTitle": (
                                    exec_result.source_attribution
                                    or spec.source_attribution
                                    or "Catalogue PostgreSQL NAU"
                                ),
                                "source_document": (
                                    exec_result.source_attribution
                                    or spec.source_attribution
                                    or "Catalogue PostgreSQL NAU"
                                ),
                                "snippet": str(exec_result.data)[:500],
                                "chunk_id": f"tool-{spec.name}",
                            }
                        )

        return records, collected_chunks, gate_action_prompt, rag_tool_meta

    async def _generate_reply_with_provider(
        self,
        *,
        sub_agent: VisionSubAgent,
        state: VisionAgentState,
        config: RunnableConfig,
        extra_chunks: list[dict[str, Any]] | None = None,
        rag_tool_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute local-first LLM provider or offline deterministic fallback cleanly."""
        import app.services.llm_service as llm_mod

        configurable = config.get("configurable") or {}
        req_payload: ChatMessageRequest = configurable["request_payload"]
        sub_cfg = self.get_subagent_config(sub_agent)

        base_chunks = list(state.get("retrieved_chunks") or [])
        if extra_chunks:
            base_chunks.extend(extra_chunks)

        # SA-62 / SA-63 / SA-70: Propagate RAG tool CRAG status or run automatic SA-61 fallback
        intent_name = str(state.get("intent") or "GENERAL_ORIENTATION")
        lang_code = str(state.get("detected_language") or "fr")
        dialect = state.get("detected_dialect", "French")
        db_session: AsyncSession | None = configurable.get("db")
        is_no_rag_turn = llm_mod.is_no_rag_conversational_turn(req_payload.message)
        effective_campus_scope = _infer_explicit_school_scope(
            req_payload.message,
            req_payload.campus_scope,
        )
        academic_intents = {
            "INQUIRE_PROGRAMS",
            "TRACK_RECOMMENDATION",
            "CHECK_ELIGIBILITY",
            "GENERAL_ORIENTATION",
        }
        rag_crag_status: CragStatus | None = None
        rag_has_grounding: bool | None = None
        rag_tool_ran = bool(rag_tool_meta and rag_tool_meta.get("executed"))

        if rag_tool_ran and rag_tool_meta is not None:
            rag_crag_status = rag_tool_meta.get("crag_status")
            rag_has_grounding = rag_tool_meta.get("has_grounding")
            if (rag_crag_status == "NO_MATCH" or not rag_has_grounding) and base_chunks:
                from app.services.agent_tools_service import catalog_chunks_ground_query

                if catalog_chunks_ground_query(req_payload.message, base_chunks):
                    rag_crag_status = "GROUNDED"
                    rag_has_grounding = True
                else:
                    base_chunks = []
            if (rag_crag_status == "NO_MATCH" or not rag_has_grounding) and not base_chunks:
                from app.services import rag_qa_service

                is_factual_query = rag_qa_service.is_specific_factual_academic_query(
                    req_payload.message
                )
                catalog_chunks = (
                    await _load_school_catalog_fallback_chunks(
                        db_session,
                        campus_scope=effective_campus_scope,
                    )
                    if not is_factual_query
                    else []
                )
                if catalog_chunks:
                    base_chunks = catalog_chunks
                    rag_crag_status = "GROUNDED"
                    rag_has_grounding = True
                elif sub_agent == "1.2_Librarian" or is_factual_query:
                    refusal_text = rag_qa_service.build_no_match_refusal_reply(
                        lang_code,
                        dialect,
                        campus_scope=effective_campus_scope,
                    )
                    return {
                        "draft_reply": refusal_text,
                        "citations": [],
                        "retrieved_chunks": [],
                        "crag_status": "NO_MATCH",
                        "has_grounding": False,
                        "provider": "crag_guard",
                        "model_used": "deterministic-refusal",
                        "used_fallback": True,
                    }
        elif (
            not base_chunks
            and db_session is not None
            and not state.get("needs_reformulation")
            and not state.get("input_blocked")
            and not is_no_rag_turn
            and (sub_agent == "1.2_Librarian" or intent_name in academic_intents)
        ):
            try:
                from app.services import rag_qa_service
                from app.services.rag_retrieval_service import (
                    REGULATORY_RAG_CATEGORIES,
                    search_knowledge_base,
                )

                rag_kwargs: dict[str, Any] = {
                    "query": req_payload.message,
                    "campus_scope": effective_campus_scope,
                    "top_k": 5,
                }
                if settings.RAG_REGULATORY_ONLY:
                    rag_kwargs["categories"] = REGULATORY_RAG_CATEGORIES
                rag_res = await search_knowledge_base(db_session, **rag_kwargs)
                insufficient_grounding = (
                    not rag_res.hits
                    or rag_res.crag_status == "NO_MATCH"
                    or not rag_qa_service.has_sufficient_concept_grounding(
                        req_payload.message,
                        rag_res,
                    )
                )
                if insufficient_grounding:
                    is_factual_query = rag_qa_service.is_specific_factual_academic_query(
                        req_payload.message
                    )
                    catalog_chunks = (
                        await _load_school_catalog_fallback_chunks(
                            db_session,
                            campus_scope=effective_campus_scope,
                        )
                        if not is_factual_query
                        else []
                    )
                    if catalog_chunks:
                        base_chunks = catalog_chunks
                        rag_crag_status = "GROUNDED"
                        rag_has_grounding = True
                    else:
                        rag_crag_status = "NO_MATCH"
                        rag_has_grounding = False
                        if sub_agent == "1.2_Librarian" or is_factual_query:
                            refusal_text = rag_qa_service.build_no_match_refusal_reply(
                                lang_code,
                                dialect,
                                campus_scope=effective_campus_scope,
                            )
                            return {
                                "draft_reply": refusal_text,
                                "citations": [],
                                "retrieved_chunks": [],
                                "crag_status": "NO_MATCH",
                                "has_grounding": False,
                                "provider": "crag_guard",
                                "model_used": "deterministic-refusal",
                                "used_fallback": True,
                            }
                else:
                    rag_crag_status = rag_res.crag_status
                    rag_has_grounding = rag_res.has_grounding
                    base_chunks = rag_res.to_chat_context_chunks()
            except Exception as exc:
                logger.warning("Automatic SA-61 RAG retrieval skipped/failed: %s", exc)

        # Proactively prepend full PostgreSQL program catalog on program-listing queries
        # so VISION never omits active filières or confuses IIT/ISB/ISA school boundaries
        # (skip when caller explicitly supplied context_chunks).
        catalog_chunks_injected = False
        if (
            db_session is not None
            and not state.get("retrieved_chunks")
            and not extra_chunks
            and not is_no_rag_turn
            and not state.get("input_blocked")
            and _is_program_catalog_listing_query(req_payload.message)
        ):
            catalog_scope = _infer_catalog_school_scope(
                req_payload.message, req_payload.campus_scope
            )
            catalog_chunks = await _load_school_catalog_fallback_chunks(
                db_session,
                campus_scope=catalog_scope,
                user_message=req_payload.message,
            )
            if catalog_chunks:
                existing_ids = {c.get("chunk_id") for c in base_chunks}
                prepended = [c for c in catalog_chunks if c.get("chunk_id") not in existing_ids]
                base_chunks = [*prepended, *base_chunks]
                rag_crag_status = "GROUNDED"
                rag_has_grounding = True
                catalog_chunks_injected = True

        if base_chunks:
            _, base_chunks = llm_mod._select_and_format_rag_chunks(base_chunks, max_tokens=1500)

        citations_models = llm_mod._build_citations(base_chunks or None)
        citations_dicts = [c.model_dump() for c in citations_models]

        payload_updates: dict[str, Any] = {}
        if base_chunks:
            payload_updates["context_chunks"] = base_chunks
        if effective_campus_scope != req_payload.campus_scope:
            payload_updates["campus_scope"] = effective_campus_scope
        effective_payload = (
            req_payload.model_copy(update=payload_updates) if payload_updates else req_payload
        )
        messages = llm_mod._build_messages(
            effective_payload,
            lang_code,
            dialect,
            intent_name,
            history_turns=state.get("recent_turns"),
            rolling_summary=state.get("rolling_summary"),
            declared_facts=state.get("declared_facts"),
            sub_agent_addon=format_subagent_prompt(sub_cfg),
        )

        active_settings = llm_mod.settings
        provider = str(active_settings.LLM_PROVIDER).lower().strip()
        api_key_set = bool(str(active_settings.LLM_API_KEY).strip())
        # Local-first open-source compatibility (U6): Ollama needs no cloud key;
        # OpenAI-compatible servers (e.g. local vLLM or configured endpoint) use API key if set.
        can_call_remote = provider == "ollama" or (
            provider == "openai_compatible" and api_key_set
        )

        used_fallback = False
        if provider == "mock" or (
            not can_call_remote and bool(active_settings.LLM_FALLBACK_TO_MOCK)
        ):
            reply_text = llm_mod._generate_deterministic_fallback_reply(
                lang_code=lang_code,
                dialect=dialect,
                intent=intent_name,
                is_authenticated=bool(state.get("is_authenticated", False)),
                citations=citations_models,
                user_message=req_payload.message,
            )
            model_used = "smartcampus-fallback-v1"
            used_fallback = True
        elif not can_call_remote:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="LLM_API_KEY is not configured and LLM_FALLBACK_TO_MOCK is disabled.",
            )
        else:
            try:
                stream_cb = configurable.get("stream_callback")
                if stream_cb is not None:
                    reply_text, model_used = await llm_mod._call_openai_compatible_api_stream(
                        messages,
                        on_token=stream_cb,
                        temperature=sub_cfg.temperature,
                        max_tokens=sub_cfg.max_tokens,
                    )
                else:
                    reply_text, model_used = await llm_mod._call_openai_compatible_api(
                        messages,
                        temperature=sub_cfg.temperature,
                        max_tokens=sub_cfg.max_tokens,
                    )
                used_fallback = False
            except HTTPException:
                if not bool(active_settings.LLM_FALLBACK_TO_MOCK):
                    raise
                logger.warning(
                    "LLM provider '%s' unavailable; falling back to deterministic reply.",
                    provider,
                )
                reply_text = llm_mod._generate_deterministic_fallback_reply(
                    lang_code=lang_code,
                    dialect=dialect,
                    intent=intent_name,
                    is_authenticated=bool(state.get("is_authenticated", False)),
                    citations=citations_models,
                    user_message=req_payload.message,
                )
                model_used = "smartcampus-fallback-v1"
                used_fallback = True

        if rag_crag_status == "LOW_CONFIDENCE":
            from app.services.rag_qa_service import build_low_confidence_disclaimer

            disclaimer = build_low_confidence_disclaimer(lang_code, dialect)
            if disclaimer not in reply_text:
                reply_text = f"{reply_text.rstrip()}\n\n{disclaimer}"

        data_sources_used: list[str] = list((rag_tool_meta or {}).get("data_sources_used") or [])
        control_loop_iterations = (rag_tool_meta or {}).get("control_loop_iterations")
        if not data_sources_used:
            if rag_has_grounding or rag_tool_ran:
                data_sources_used.append("BDV_RAG")
            if catalog_chunks_injected or any(
                (t.get("status") == "EXECUTED" and t.get("tool_name") != "rag_hybrid_search_tool")
                for t in (state.get("tool_calls") or [])
            ):
                data_sources_used.append("BDR_SQL")

        return {
            "draft_reply": reply_text,
            "citations": citations_dicts,
            "retrieved_chunks": base_chunks,
            "crag_status": rag_crag_status,
            "has_grounding": rag_has_grounding,
            "data_sources_used": data_sources_used,
            "control_loop_iterations": control_loop_iterations,
            "provider": provider,
            "model_used": model_used,
            "used_fallback": used_fallback,
        }

    # ── LangGraph Nodes ──────────────────────────────────────────────────────

    async def _node_input_guardrail(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> dict[str, Any]:
        """Node 1 (Rules): Prompt-injection, out-of-corpus trap, and off-topic pre-filter."""
        import app.services.llm_service as llm_mod

        visited = _append_visited(state, NODE_INPUT_GUARDRAIL)
        user_message = str(state.get("user_message") or "")
        lang_code, dialect = llm_mod.detect_dialect(
            user_message,
            language_hint=state.get("language_hint", "auto"),
            explicit_dialect=state.get("explicit_dialect"),
        )

        input_guard = check_input_guardrail(
            user_message,
            lang_code=lang_code,
            dialect=dialect,
        )

        if input_guard.is_blocked:
            refusal = input_guard.refusal_message or llm_mod.FRENCH_REFORMULATION_FALLBACK_FR
            guard_action = (
                input_guard.guardrail_type.value
                if input_guard.guardrail_type
                else "INPUT_BLOCKED"
            )
            elapsed = max(
                1,
                int((time.perf_counter_ns() - int(state.get("started_at_ns", 0))) / 1_000_000),
            )
            return {
                "nodes_visited": visited,
                "detected_language": lang_code,
                "detected_dialect": dialect,
                "input_blocked": True,
                "guardrail_triggered": True,
                "guardrail_action": guard_action,
                "draft_reply": refusal,
                "final_reply": refusal,
                "intent": "OUT_OF_CORPUS_TRAP",
                "active_sub_agent": "1.1_Listener",
                "action_prompt": None,
                "suggested_actions": [
                    "Découvrir les vraies filières IIT / ISB / ISA",
                    "Parler à un conseiller NAU",
                ],
                "provider": "guardrail_node",
                "model_used": "smartcampus-guardrail-v1",
                "used_fallback": True,
                "comprehension_confidence": 1.0,
                "needs_reformulation": False,
                "reformulation_prompt": None,
                "recent_turns": [],
                "declared_facts": {},
                "rolling_summary": None,
                "history_turn_count": None,
                "retrieved_chunks": [],
                "citations": [],
                "crag_status": None,
                "has_grounding": None,
                "tool_calls": [],
                "hitl_interrupt": None,
                "outbox_events": [],
                "latency_ms": elapsed,
            }

        return {
            "nodes_visited": visited,
            "detected_language": lang_code,
            "detected_dialect": dialect,
            "input_blocked": False,
            "guardrail_triggered": False,
            "guardrail_action": None,
        }

    async def _node_listener_1_1(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> dict[str, Any]:
        """Node 2 (`1.1_Listener`): Load 3-tier memory, normalize Arabizi, detect intent."""
        import app.services.llm_service as llm_mod

        visited = _append_visited(state, NODE_LISTENER)
        configurable = config.get("configurable") or {}
        req_payload: ChatMessageRequest = configurable["request_payload"]
        redis_client = configurable.get("redis_client")
        db: AsyncSession | None = configurable.get("db")

        session_id = str(state.get("session_id") or "")
        candidate_id = state.get("candidate_id")
        is_authenticated = bool(state.get("is_authenticated", False))
        memory_scope_key = str(
            state.get("memory_scope_key")
            or (
                f"candidate:{candidate_id}"
                if (is_authenticated and candidate_id)
                else (f"account:{session_id}" if is_authenticated else f"guest:{session_id}")
            )
        )

        # 1. Load Hot Redis conversation history (last 6-8 turns, bounded <= 16 messages)
        # Keyed strictly by auth scope (guest:<sid> vs candidate:<cid> vs account:<aid>).
        hot_svc = llm_mod.HotConversationService(redis_client=redis_client)

        history_turns: list[Any] = []
        if req_payload.history:
            history_turns = list(req_payload.history)
        else:
            try:
                cached_turns = await hot_svc.get_history(memory_scope_key)
                if cached_turns:
                    history_turns = list(cached_turns)
            except Exception as exc:
                logger.debug(
                    "Unable to read hot history from Redis for %s: %s", memory_scope_key, exc
                )

        # 2. Load Warm declared facts & rolling summary:
        #    - Unauthenticated guests ONLY read Redis GuestSessionService (7-day TTL).
        #    - Authenticated callers NEVER read GuestSessionService (prevents IDOR/poisoning);
        #      authenticated students read PostgreSQL CandidateProfile via JWT candidate_id.
        declared_facts: dict[str, Any] = dict(state.get("declared_facts") or {})
        existing_summary: str | None = state.get("rolling_summary") or None
        restored_status: CandidateStatus = state.get("candidate_status", "ANONYMOUS")

        if not is_authenticated:
            guest_svc = llm_mod.GuestSessionService(
                redis_client=redis_client,
                default_ttl=settings.GUEST_SESSION_TTL_SECONDS,
            )
            try:
                guest_data = await guest_svc.get_session(session_id)
                if guest_data:
                    if isinstance(guest_data.get("declared_facts"), dict):
                        declared_facts.update(guest_data["declared_facts"])
                    for field_name in (
                        "school_target",
                        "current_education_level",
                        "current_specialty",
                        "bac_section",
                        "declared_overall_avg",
                        "preferred_language",
                    ):
                        if guest_data.get(field_name) is not None:
                            declared_facts[field_name] = guest_data[field_name]
                    if guest_data.get("rolling_summary"):
                        existing_summary = str(guest_data["rolling_summary"])
                    raw_step = guest_data.get("step")
                    if (
                        restored_status == "ANONYMOUS"
                        and isinstance(raw_step, str)
                        and raw_step in _VALID_JOURNEY_STATUSES
                    ):
                        restored_status = raw_step  # type: ignore[assignment]
            except Exception as exc:
                logger.debug("Unable to read guest session from Redis for %s: %s", session_id, exc)

        # Strict Give-or-Keep + anti-IDOR separation: ONLY read CandidateProfile when
        # authenticated with a verified JWT candidate_id (never fall back to session_id).
        if is_authenticated and candidate_id and db is not None:
            try:
                cand_uuid = UUID(str(candidate_id))
                cand_profile = await db.get(CandidateProfile, cand_uuid)
                if cand_profile:
                    if cand_profile.facts and isinstance(cand_profile.facts, dict):
                        declared_facts.update(cand_profile.facts)
                    edu_level = getattr(cand_profile, "current_education_level", None)
                    if edu_level:
                        declared_facts["current_education_level"] = edu_level
                    if cand_profile.current_specialty:
                        declared_facts["current_specialty"] = cand_profile.current_specialty
                    if cand_profile.preferred_language:
                        declared_facts["preferred_language"] = cand_profile.preferred_language
                    if cand_profile.declared_overall_avg is not None:
                        declared_facts["declared_overall_avg"] = float(
                            cand_profile.declared_overall_avg
                        )
                    if cand_profile.summary and not existing_summary:
                        existing_summary = cand_profile.summary
                    prof_journey = (
                        cand_profile.facts.get("orientation_journey")
                        if isinstance(cand_profile.facts, dict)
                        else None
                    )
                    if (
                        isinstance(prof_journey, dict)
                        and restored_status == "AUTHENTICATED"
                        and isinstance(prof_journey.get("stage"), str)
                        and prof_journey["stage"] in _VALID_JOURNEY_STATUSES
                    ):
                        restored_status = prof_journey["stage"]  # type: ignore[assignment]
            except Exception as exc:
                logger.debug(
                    "Unable to read CandidateProfile for %s: %s",
                    candidate_id,
                    exc,
                )
                try:
                    await db.rollback()
                except Exception:
                    pass

        user_message = str(state.get("user_message") or "")
        extracted_facts, newly_extracted = extract_profile_facts_from_message(
            user_message,
            existing_facts=declared_facts,
            campus_scope=state.get("campus_scope", "all"),
        )
        if newly_extracted:
            declared_facts = extracted_facts

        rolling_summary = llm_mod.build_rolling_summary(
            declared_facts=declared_facts,
            recent_turns=history_turns,
            existing_summary=existing_summary,
            latest_query=user_message,
        )

        # 3. Arabizi pre-normalization + intent & confidence assessment
        lang_code = str(state.get("detected_language") or "fr")
        dialect = state.get("detected_dialect", "French")

        # Preserve prior conversation language on purely numeric slot-fill replies (e.g. "15.5")
        journey_meta = declared_facts.get("orientation_journey")
        if (
            isinstance(journey_meta, dict)
            and not re.search(r"[a-zA-ZÀ-ÿ\u0600-\u06ff]", user_message)
            and journey_meta.get("last_language")
        ):
            lang_code = str(journey_meta["last_language"])
            saved_dialect = journey_meta.get("last_dialect")
            if saved_dialect in {"French", "Tunisian_Derja", "Arabizi"}:
                dialect = saved_dialect  # type: ignore[assignment]

        arabizi_norm = normalize_arabizi_to_french(user_message)

        intent, sub_agent, action_prompt, suggested_actions = llm_mod.classify_intent_and_subagent(
            user_message,
            is_authenticated=is_authenticated,
            lang_code=lang_code,
        )

        if intent == "CLARIFICATION_REQUIRED":
            confidence, needs_reformulation = 0.25, True
        else:
            confidence, needs_reformulation = llm_mod.assess_comprehension_confidence(
                user_message,
                lang_code=lang_code,
                intent=intent,
            )

        # SA-74: Progressive multi-turn orientation slot-filling continuation
        is_social_turn = llm_mod.is_no_rag_conversational_turn(user_message)
        in_active_profiling = restored_status == "PROFILING" or bool(
            isinstance(journey_meta, dict) and journey_meta.get("awaiting_slot")
        )
        has_academic_facts = bool(
            set(newly_extracted)
            & {"diploma_type", "bac_section", "diploma_specialty", "average", "subjects"}
        )
        has_interest_followup = in_active_profiling and bool(
            set(newly_extracted) & {"interests", "preferred_school"}
        )
        is_arabic_orientation_ask = intent == "GENERAL_ORIENTATION" and any(
            cue in user_message for cue in ("التوجيه", "توجيه", "اختيار التخصص", "نحب نعرف اختصاصي")
        )
        is_declarative_slot_reply = (
            in_active_profiling
            and has_academic_facts
            and intent == "INQUIRE_PROGRAMS"
            and "?" not in user_message
            and "؟" not in user_message
            and not re.search(
                r"\b(quels?|quelles?|combien|frais|tarif|chnoma|chnoua|9adech|comment)\b|"
                r"(ما هي|كم|قداش)",
                user_message,
                re.IGNORECASE,
            )
        )
        if is_arabic_orientation_ask:
            intent = "TRACK_RECOMMENDATION"
            sub_agent = "1.5_Advisor"
            confidence = max(confidence, 0.90)
            needs_reformulation = False
        elif (
            not is_social_turn
            and (
                (
                    intent in {"GENERAL_ORIENTATION", "CLARIFICATION_REQUIRED"}
                    and (has_academic_facts or has_interest_followup)
                )
                or is_declarative_slot_reply
            )
        ):
            confidence = max(confidence, 0.90)
            needs_reformulation = False
            preview = build_profile_state(
                declared_facts,
                current_status=restored_status,
                campus_scope=state.get("campus_scope", "all"),
            )
            if preview.is_ready_for_scoring:
                intent = "TRACK_RECOMMENDATION"
                sub_agent = "1.5_Advisor"
            else:
                intent = "CHECK_ELIGIBILITY"
                sub_agent = "1.3_Gatekeeper"
        else:
            # SA-84: Keep active multi-turn 1.6_Registrar flows on 1.6_Registrar
            reg_meta = declared_facts.get("registrar_journey")
            in_active_registrar = bool(
                state.get("is_authenticated")
                and isinstance(reg_meta, dict)
                and (
                    reg_meta.get("awaiting_confirmation")
                    or (
                        reg_meta.get("active_intent")
                        in {"START_PREINSCRIPTION", "BOOK_INTERVIEW_SLOT", "RESCHEDULE_INTERVIEW"}
                        and (
                            reg_meta.get("pending_slot")
                            or reg_meta.get("proposed_slots")
                            or reg_meta.get("awaiting_school_or_program")
                            or not reg_meta.get("school_code")
                            or not reg_meta.get("program_code")
                        )
                    )
                )
            )
            if in_active_registrar and not is_social_turn:
                from app.services.registrar_journey_service import match_registrar_intent

                if match_registrar_intent(user_message, declared_facts=declared_facts) is not None:
                    intent = "PREINSCRIPTION_AND_RELEVE"
                    sub_agent = "1.6_Registrar"
                    confidence = max(confidence, 0.90)
                    needs_reformulation = False

        reformulation_msg = (
            llm_mod._build_reformulation_fallback_reply(lang_code, dialect)
            if needs_reformulation
            else None
        )

        updates: dict[str, Any] = {
            "nodes_visited": visited,
            "candidate_status": restored_status,
            "detected_language": lang_code,
            "detected_dialect": dialect,
            "recent_turns": [_serialize_turn(t) for t in history_turns],
            "history_turn_count": len(history_turns),
            "declared_facts": declared_facts,
            "rolling_summary": rolling_summary,
            "normalized_french_query": (
                arabizi_norm.normalized_french
                if (arabizi_norm.is_arabizi or dialect == "Arabizi")
                else None
            ),
            "intent": intent,
            "active_sub_agent": sub_agent,
            "action_prompt": action_prompt,
            "suggested_actions": suggested_actions,
            "comprehension_confidence": confidence,
            "needs_reformulation": needs_reformulation,
            "reformulation_prompt": reformulation_msg,
        }

        if needs_reformulation:
            provider = str(llm_mod.settings.LLM_PROVIDER).lower().strip()
            updates.update(
                {
                    "draft_reply": (
                        reformulation_msg or llm_mod.FRENCH_REFORMULATION_FALLBACK_FR
                    ),
                    "provider": provider,
                    "model_used": "smartcampus-clarification-fallback-v1",
                    "used_fallback": True,
                    "citations": [
                        c.model_dump()
                        for c in llm_mod._build_citations(state.get("retrieved_chunks") or None)
                    ],
                }
            )

        return updates

    async def _node_supervisor_router(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> dict[str, Any]:
        """Node 3 (`VISION` Supervisor): Route intent to specialized sub-agent 1.2..1.6."""
        visited = _append_visited(state, NODE_SUPERVISOR_ROUTER)
        user_message = str(state.get("user_message") or "")
        intent = str(state.get("intent") or "GENERAL_ORIENTATION")
        sub_agent: VisionSubAgent = state.get("active_sub_agent", "1.1_Listener")
        is_authenticated = bool(state.get("is_authenticated", False))

        # Detect explicit VLM/OCR extraction requests -> 1.4_Reader
        if _should_route_to_reader(user_message, intent):
            sub_agent = "1.4_Reader"
            intent = "TRANSCRIPT_OCR_EXTRACTION"

        next_status = _derive_next_candidate_status(
            state.get("candidate_status", "ANONYMOUS"),
            is_authenticated=is_authenticated,
            sub_agent=sub_agent,
            intent=intent,
        )

        # Direct 1.1_Listener intents (greeting, governance, privacy, guest policy)
        if sub_agent == "1.1_Listener":
            gen = await self._generate_reply_with_provider(
                sub_agent="1.1_Listener",
                state=state,
                config=config,
            )
            return {
                "nodes_visited": visited,
                "active_sub_agent": "1.1_Listener",
                "routed_node": NODE_OUTPUT_GUARDRAIL,
                "candidate_status": next_status,
                **gen,
            }

        target_node = SUBAGENT_TO_NODE[sub_agent]
        return {
            "nodes_visited": visited,
            "intent": intent,
            "active_sub_agent": sub_agent,
            "routed_node": target_node,
            "candidate_status": next_status,
        }

    def _make_subagent_node(
        self,
        sub_agent: VisionSubAgent,
        node_name: str,
    ) -> Callable[[VisionAgentState, RunnableConfig], Awaitable[dict[str, Any]]]:
        """Factory building each specialized VISION sub-agent LangGraph node (1.2..1.6)."""

        async def _subagent_node(
            state: VisionAgentState,
            config: RunnableConfig,
        ) -> dict[str, Any]:
            visited = _append_visited(state, node_name)
            sub_cfg = self.get_subagent_config(sub_agent)
            context = self._build_tool_context(state, config)

            # 1. Enforce "Give or Keep" auth gate on protected sub-agents (1.4 / 1.6)
            if sub_cfg.requires_auth and not context.is_authenticated:
                interrupt_spec = HitlInterruptSpec(
                    reason="AUTH_REQUIRED",
                    sub_agent=sub_agent,
                    prompt_message=(
                        "Authentification requise (règle Give or Keep) avant le dépôt d'un "
                        "relevé officiel, la préinscription ou la réservation d'un entretien."
                    ),
                    action_prompt="AUTH_REQUIRED",
                    required_confirmation_fields=["authentication"],
                    payload={
                        "sub_agent": sub_agent,
                        "intent": state.get("intent"),
                        "session_id": context.session_id,
                    },
                )
                gen = await self._generate_reply_with_provider(
                    sub_agent=sub_agent,
                    state={**state, "action_prompt": "AUTH_REQUIRED"},
                    config=config,
                )
                return {
                    "nodes_visited": visited,
                    "active_sub_agent": sub_agent,
                    "action_prompt": "AUTH_REQUIRED",
                    "hitl_interrupt": interrupt_spec.model_dump(),
                    **gen,
                }

            # 2. Invoke registered custom handler if plugged in by SA-74 / SA-82 / SA-84
            custom_handler = self._subagent_handlers.get(sub_agent)
            if custom_handler is not None:
                custom_out = await custom_handler(state, context, sub_cfg)
                proposed_status = custom_out.get("candidate_status")
                if isinstance(proposed_status, str):
                    assert_vision_status_transition_allowed(
                        proposed_status,
                        current_status=state.get("candidate_status"),
                        require_current_status=True,
                    )
                custom_out["nodes_visited"] = visited
                custom_out.setdefault("active_sub_agent", sub_agent)
                return custom_out

            # 2b. SA-74 Progressive Orientation Journey (Steps 1–4: 1.3_Gatekeeper & 1.5_Advisor)
            configurable = config.get("configurable") or {}
            has_explicit_tools = bool(configurable.get("requested_tool_calls"))
            user_msg = str(state.get("user_message") or "")
            facts_now = state.get("declared_facts") or {}
            if (
                sub_agent in {"1.3_Gatekeeper", "1.5_Advisor"}
                and not has_explicit_tools
                and not is_explicit_program_comparison(user_msg)
            ):
                journey_res = await advance_orientation_journey(
                    context.db,
                    message=user_msg,
                    existing_facts=facts_now,
                    current_status=state.get("candidate_status", "ANONYMOUS"),
                    lang_code=str(state.get("detected_language") or "fr"),
                    dialect=state.get("detected_dialect", "French"),
                    is_authenticated=context.is_authenticated,
                    campus_scope=context.campus_scope,
                    candidate_id=context.candidate_id,
                )
                if journey_res.handled:
                    import app.services.llm_service as llm_mod
                    from app.services import rag_qa_service

                    resolved_sub: VisionSubAgent = (
                        "1.5_Advisor"
                        if (
                            journey_res.evaluation is not None
                            and bool(journey_res.evaluation.recommendations)
                        )
                        else sub_agent
                    )

                    active_settings = llm_mod.settings
                    provider_name = str(active_settings.LLM_PROVIDER).lower().strip()
                    has_api_key = bool(str(active_settings.LLM_API_KEY).strip())
                    can_call_live_llm = provider_name == "ollama" or (
                        provider_name == "openai_compatible" and has_api_key
                    )
                    force_french = bool(getattr(active_settings, "LLM_FORCE_FRENCH_OUTPUT", False))

                    # When SA-79 computed concrete eligibility/shortlist from PostgreSQL:
                    # - If LLM_FORCE_FRENCH_OUTPUT & live LLM are active, pass the grounded
                    #   shortlist to qwen3:8b / SmartCampus-Qwen-V4 for a concise French response.
                    # - Otherwise (mock / deterministic tests), return sa74-orientation-journey-v1.
                    if journey_res.evaluation is not None:
                        citations_dicts = [c.model_dump() for c in journey_res.citations]
                        tool_dicts = [tc.model_dump() for tc in journey_res.tool_calls]
                        if force_french and can_call_live_llm:
                            eval_summary = journey_res.reply_text
                            prior_summary = str(state.get("rolling_summary") or "").strip()
                            header = (
                                "[Évaluation SA-79 calculée — "
                                "cite uniquement ces filières et scores]"
                            )
                            combined_summary = (
                                f"{prior_summary}\n\n{header}\n{eval_summary}"
                                if prior_summary
                                else f"{header}\n{eval_summary}"
                            )
                            gen = await self._generate_reply_with_provider(
                                sub_agent=resolved_sub,
                                state={
                                    **state,
                                    "candidate_status": journey_res.next_status,
                                    "declared_facts": journey_res.updated_declared_facts,
                                    "rolling_summary": combined_summary,
                                },
                                config=config,
                                extra_chunks=citations_dicts,
                            )
                            return {
                                "nodes_visited": visited,
                                "active_sub_agent": resolved_sub,
                                "candidate_status": journey_res.next_status,
                                "declared_facts": journey_res.updated_declared_facts,
                                "tool_calls": [*(state.get("tool_calls") or []), *tool_dicts],
                                "action_prompt": journey_res.action_prompt,
                                "suggested_actions": journey_res.suggested_actions,
                                **gen,
                            }
                        return {
                            "nodes_visited": visited,
                            "active_sub_agent": resolved_sub,
                            "candidate_status": journey_res.next_status,
                            "declared_facts": journey_res.updated_declared_facts,
                            "draft_reply": journey_res.reply_text,
                            "citations": citations_dicts,
                            "retrieved_chunks": citations_dicts,
                            "tool_calls": [*(state.get("tool_calls") or []), *tool_dicts],
                            "action_prompt": journey_res.action_prompt,
                            "suggested_actions": journey_res.suggested_actions,
                            "crag_status": "GROUNDED" if citations_dicts else None,
                            "has_grounding": bool(citations_dicts),
                            "provider": "orientation_journey",
                            "model_used": "sa74-orientation-journey-v1",
                            "used_fallback": False,
                        }

                    # Slot-filling turn (profile still incomplete):
                    # 1. If the user asked a specific factual academic policy question (e.g.
                    #    "Quelle est la moyenne minimale exigée pour la passerelle Bac+3 ?")
                    #    without supplying personal grades, preserve SA-61/CRAG grounding & refusal.
                    # 2. If a live LLM provider (Ollama / OpenAI-compatible with key) is active,
                    #    delegate phrasing through _generate_reply_with_provider (runs SA-61 RAG
                    #    + live LLM + output_guardrail) while persisting PROFILING state.
                    is_factual_policy_q = (
                        rag_qa_service.is_specific_factual_academic_query(user_msg)
                        and journey_res.profile.average is None
                        and not journey_res.profile.bac_section
                    )
                    if is_factual_policy_q:
                        gen = await self._generate_reply_with_provider(
                            sub_agent=resolved_sub,
                            state=state,
                            config=config,
                        )
                        return {
                            "nodes_visited": visited,
                            "active_sub_agent": resolved_sub,
                            "candidate_status": state.get("candidate_status", "ANONYMOUS"),
                            "declared_facts": facts_now,
                            **gen,
                        }

                    if can_call_live_llm:
                        gen = await self._generate_reply_with_provider(
                            sub_agent=resolved_sub,
                            state={
                                **state,
                                "candidate_status": journey_res.next_status,
                                "declared_facts": journey_res.updated_declared_facts,
                            },
                            config=config,
                        )
                        return {
                            "nodes_visited": visited,
                            "active_sub_agent": resolved_sub,
                            "candidate_status": journey_res.next_status,
                            "declared_facts": journey_res.updated_declared_facts,
                            "action_prompt": journey_res.action_prompt,
                            "suggested_actions": journey_res.suggested_actions,
                            **gen,
                        }

                    return {
                        "nodes_visited": visited,
                        "active_sub_agent": resolved_sub,
                        "candidate_status": journey_res.next_status,
                        "declared_facts": journey_res.updated_declared_facts,
                        "draft_reply": journey_res.reply_text,
                        "citations": [],
                        "retrieved_chunks": [],
                        "tool_calls": list(state.get("tool_calls") or []),
                        "action_prompt": journey_res.action_prompt,
                        "suggested_actions": journey_res.suggested_actions,
                        "crag_status": None,
                        "has_grounding": False,
                        "provider": "orientation_journey",
                        "model_used": "sa74-orientation-journey-v1",
                        "used_fallback": False,
                    }

            # 2c. SA-84 Progressive Registrar Accompaniment (Steps 5–8: SA-82 / SA-87 / SA-83)
            if sub_agent == "1.6_Registrar" and not has_explicit_tools and context.is_authenticated:
                from app.core.deps import CurrentActor
                from app.services.registrar_journey_service import (
                    advance_registrar_journey,
                    match_registrar_intent,
                )

                r_intent_preview = match_registrar_intent(user_msg, declared_facts=facts_now)
                # Let SA-70 tool_dispatcher execute start_qcm_session_tool with AuditLog when wired
                if r_intent_preview is not None and not (
                    r_intent_preview == "START_QCM"
                    and self.tool_dispatcher is not None
                    and self.auto_select_tools
                ):
                    reg_actor = CurrentActor(
                        account_id=context.account_id or "anonymous",
                        role=context.actor_role,
                        candidate_id=context.candidate_id,
                    )
                    reg_res = await advance_registrar_journey(
                        context.db,
                        message=user_msg,
                        actor=reg_actor,
                        declared_facts=facts_now,
                        current_status=state.get("candidate_status", "AUTHENTICATED"),
                        dialect=state.get("detected_dialect", "French"),
                        campus_scope=context.campus_scope,
                    )
                    if reg_res.handled:
                        next_st = state.get("candidate_status")
                        if reg_res.next_status and reg_res.next_status != next_st:
                            assert_vision_status_transition_allowed(
                                reg_res.next_status,
                                current_status=next_st,
                                require_current_status=False,
                            )
                            next_st = reg_res.next_status
                        tool_dicts = [tc.model_dump() for tc in reg_res.tool_calls]
                        return {
                            "nodes_visited": visited,
                            "active_sub_agent": "1.6_Registrar",
                            "candidate_status": next_st,
                            "declared_facts": reg_res.updated_declared_facts,
                            "draft_reply": reg_res.reply_text,
                            "citations": [],
                            "retrieved_chunks": [],
                            "tool_calls": [*(state.get("tool_calls") or []), *tool_dicts],
                            "action_prompt": reg_res.action_prompt,
                            "suggested_actions": reg_res.suggested_actions,
                            "hitl_interrupt": reg_res.hitl_interrupt,
                            "crag_status": None,
                            "has_grounding": False,
                            "provider": "registrar_journey",
                            "model_used": "sa84-registrar-journey-v1",
                            "used_fallback": False,
                        }

            # 3. Execute explicit or dynamically selected sub-agent tools (SA-70)
            tool_records, tool_chunks, gate_prompt, rag_tool_meta = (
                await self._run_subagent_tools(
                    sub_agent=sub_agent,
                    state=state,
                    context=context,
                    config=config,
                )
            )

            # 4. Surface HITL confirmation metadata for 1.4_Reader low-confidence / mismatch
            hitl_dict = state.get("hitl_interrupt")
            action_prompt = gate_prompt or state.get("action_prompt")
            if sub_agent == "1.4_Reader" and context.is_authenticated:
                action_prompt = action_prompt or "UPLOAD_RELEVE"
                transcript_meta = (state.get("declared_facts") or {}).get(
                    "transcript_extraction"
                ) or {}
                if transcript_meta.get("discrepancy_detected"):
                    hitl_dict = HitlInterruptSpec(
                        reason="RH_MISMATCH_ESCALATION",
                        sub_agent="1.4_Reader",
                        prompt_message=(
                            "Écart détecté entre les notes déclarées et le relevé extrait ; "
                            "confirmation candidat / vérification RH requise."
                        ),
                        action_prompt="UPLOAD_RELEVE",
                        required_confirmation_fields=list(
                            transcript_meta.get("low_confidence_fields") or ["general_average"]
                        ),
                        payload={"transcript_extraction": transcript_meta},
                    ).model_dump()
                elif transcript_meta.get("needs_manual_review"):
                    hitl_dict = HitlInterruptSpec(
                        reason="RELEVE_CONFIRMATION",
                        sub_agent="1.4_Reader",
                        prompt_message=(
                            "Certains champs extraits du relevé ont un score de confiance "
                            "inférieur au seuil ; veuillez confirmer ces valeurs."
                        ),
                        action_prompt="UPLOAD_RELEVE",
                        required_confirmation_fields=list(
                            transcript_meta.get("low_confidence_fields") or []
                        ),
                        payload={"transcript_extraction": transcript_meta},
                    ).model_dump()

            gen = await self._generate_reply_with_provider(
                sub_agent=sub_agent,
                state=state,
                config=config,
                extra_chunks=tool_chunks or None,
                rag_tool_meta=rag_tool_meta,
            )
            return {
                "nodes_visited": visited,
                "active_sub_agent": sub_agent,
                "action_prompt": action_prompt,
                "tool_calls": [*(state.get("tool_calls") or []), *tool_records],
                "hitl_interrupt": hitl_dict,
                **gen,
            }

        _subagent_node.__name__ = f"node_{node_name}"
        return _subagent_node

    async def _node_output_guardrail(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> dict[str, Any]:
        """Cross-cutting Output Guardrail: HITL no-promise lock + ungrounded fee caveat."""
        visited = _append_visited(state, NODE_OUTPUT_GUARDRAIL)
        draft_reply = str(state.get("draft_reply") or "")
        lang_code = str(state.get("detected_language") or "fr")
        dialect = state.get("detected_dialect", "French")

        # Defense in depth: verify current state never carries a forbidden admission status
        current_status = state.get("candidate_status")
        if isinstance(current_status, str) and current_status in FORBIDDEN_AGENT_STATUSES:
            raise PermissionError(
                f"HITL governance violation detected in OutputGuardrail: status='{current_status}'."
            )

        output_guard = check_output_guardrail(
            draft_reply,
            context_chunks=state.get("retrieved_chunks") or state.get("citations") or [],
            has_rag_grounding=bool(state.get("has_grounding")),
            lang_code=lang_code,
            dialect=dialect,
        )

        final_reply = output_guard.sanitized_text if output_guard.was_modified else draft_reply
        guardrail_triggered = bool(state.get("guardrail_triggered", False))
        guardrail_action = state.get("guardrail_action")

        if output_guard.was_modified:
            guardrail_triggered = True
            guardrail_action = (
                output_guard.guardrail_type.value
                if output_guard.guardrail_type
                else "OUTPUT_MODIFIED"
            )

        elapsed = max(
            1,
            int((time.perf_counter_ns() - int(state.get("started_at_ns", 0))) / 1_000_000),
        )
        return {
            "nodes_visited": visited,
            "final_reply": final_reply,
            "guardrail_triggered": guardrail_triggered,
            "guardrail_action": guardrail_action,
            "latency_ms": elapsed,
        }

    async def _node_persist_memory(
        self,
        state: VisionAgentState,
        config: RunnableConfig,
    ) -> dict[str, Any]:
        """Persist new turns to Hot Redis memory and rolling summary to Warm Postgres."""
        import app.services.llm_service as llm_mod

        visited = _append_visited(state, NODE_PERSIST_MEMORY)
        configurable = config.get("configurable") or {}
        redis_client = configurable.get("redis_client")
        db: AsyncSession | None = configurable.get("db")

        session_id = str(state.get("session_id") or "")
        candidate_id = state.get("candidate_id")
        is_authenticated = bool(state.get("is_authenticated", False))
        memory_scope_key = str(
            state.get("memory_scope_key")
            or (
                f"candidate:{candidate_id}"
                if (is_authenticated and candidate_id)
                else (f"account:{session_id}" if is_authenticated else f"guest:{session_id}")
            )
        )

        user_message = str(state.get("user_message") or "")
        final_reply = str(state.get("final_reply") or "")
        rolling_summary = str(state.get("rolling_summary") or "")

        hot_svc = llm_mod.HotConversationService(redis_client=redis_client)

        try:
            await hot_svc.add_turn(memory_scope_key, role="user", content=user_message)
            await hot_svc.add_turn(memory_scope_key, role="assistant", content=final_reply)
        except Exception as exc:
            logger.debug("Unable to persist hot turns to Redis for %s: %s", memory_scope_key, exc)

        # NEVER write authenticated summaries/state into GuestSessionService (prevents IDOR leaks).
        declared_facts_state: dict[str, Any] = dict(state.get("declared_facts") or {})
        current_status_state: CandidateStatus = state.get("candidate_status", "ANONYMOUS")
        if not is_authenticated:
            guest_ttl = settings.GUEST_SESSION_TTL_SECONDS
            guest_svc = llm_mod.GuestSessionService(
                redis_client=redis_client,
                default_ttl=guest_ttl,
            )
            guest_patch = build_guest_session_patch(
                declared_facts=declared_facts_state,
                candidate_status=current_status_state,
                rolling_summary=rolling_summary,
            )
            try:
                await guest_svc.update_fields(
                    session_id,
                    guest_patch,
                    ttl_seconds=guest_ttl,
                )
            except Exception as exc:
                logger.debug(
                    "Unable to persist guest session state to Redis for %s: %s", session_id, exc
                )

        # Anti-IDOR: persist CandidateProfile ONLY using the authenticated JWT candidate_id.
        if is_authenticated and candidate_id and db is not None:
            try:
                cand_uuid = UUID(str(candidate_id))
                has_journey_facts = bool(
                    declared_facts_state.get("orientation_journey")
                    or declared_facts_state.get("registrar_journey")
                )
                cand_profile = await db.get(CandidateProfile, cand_uuid)
                cand_row = (
                    await db.get(Candidate, cand_uuid)
                    if (has_journey_facts or cand_profile is None)
                    else None
                )
                now = datetime.now(UTC)
                db_mutated = False
                if (
                    cand_profile is None
                    and has_journey_facts
                    and isinstance(cand_row, Candidate)
                ):
                    cand_profile = CandidateProfile(
                        candidate_id=cand_uuid,
                        facts={},
                        summary="",
                    )
                    db.add(cand_profile)
                if cand_profile:
                    cand_profile.summary = rolling_summary[:1200]
                    if declared_facts_state and isinstance(
                        getattr(cand_profile, "facts", None), dict
                    ):
                        merged_pg_facts = dict(cand_profile.facts)
                        merged_pg_facts.update(declared_facts_state)
                        cand_profile.facts = merged_pg_facts
                    if declared_facts_state.get("current_education_level"):
                        cand_profile.current_education_level = str(
                            declared_facts_state["current_education_level"]
                        )
                    if declared_facts_state.get("current_specialty"):
                        cand_profile.current_specialty = str(
                            declared_facts_state["current_specialty"]
                        )
                    if declared_facts_state.get("declared_overall_avg") is not None:
                        cand_profile.declared_overall_avg = Decimal(
                            f"{float(declared_facts_state['declared_overall_avg']):.2f}"
                        )
                    cand_profile.updated_at = now
                    db_mutated = True
                if has_journey_facts:
                    if (
                        isinstance(cand_row, Candidate)
                        and cand_row.status not in _POST_ORIENTATION_STATUSES
                    ):
                        prev_status = cand_row.status
                        try:
                            assert_vision_status_transition_allowed(
                                current_status_state,
                                current_status=prev_status,
                            )
                            cand_row.status = current_status_state
                            if (
                                declared_facts_state.get("preferred_school")
                                and not cand_row.school_target
                            ):
                                cand_row.school_target = str(
                                    declared_facts_state["preferred_school"]
                                ).lower()
                            cand_row.updated_at = now
                            db_mutated = True
                        except (PermissionError, ValueError):
                            logger.debug(
                                "Skipped Candidate.status update %s -> %s",
                                prev_status,
                                current_status_state,
                            )
                if db_mutated:
                    await db.commit()
            except Exception as exc:
                logger.debug("Unable to update CandidateProfile summary in DB: %s", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass

        elapsed = max(
            1,
            int((time.perf_counter_ns() - int(state.get("started_at_ns", 0))) / 1_000_000),
        )
        return {
            "nodes_visited": visited,
            "latency_ms": elapsed,
        }

    # ── Public Turn & HITL Checkpoint Execution APIs ─────────────────────────

    async def run_turn(
        self,
        turn_input: VisionTurnInput,
        *,
        redis_client: Any | None = None,
        db: AsyncSession | None = None,
        tool_dispatcher: ToolDispatcherProtocol | None = None,
        action_guard: ActionGuardProtocol | None = None,
        requested_tool_calls: list[dict[str, Any]] | None = None,
        stream_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> VisionTurnOutput:
        """Execute one full VISION supervisor turn through the compiled LangGraph graph."""
        start_ns = time.perf_counter_ns()
        payload = turn_input.payload
        resolved_session_id, memory_scope_key, resolved_thread_id = _resolve_identity_and_scope(
            turn_input
        )

        initial_status: CandidateStatus = turn_input.candidate_status
        if turn_input.is_authenticated and initial_status == "ANONYMOUS":
            initial_status = "AUTHENTICATED"
        assert_vision_status_transition_allowed(
            initial_status,
            current_status=turn_input.candidate_status,
        )

        initial_state: VisionAgentState = {
            "thread_id": resolved_thread_id,
            "session_id": resolved_session_id,
            "memory_scope_key": memory_scope_key,
            "candidate_id": turn_input.candidate_id,
            "account_id": turn_input.account_id,
            "is_authenticated": turn_input.is_authenticated,
            "actor_role": turn_input.actor_role,
            "campus_scope": payload.campus_scope or "all",
            "school_scope": turn_input.school_scope,
            "candidate_status": initial_status,
            "case_owner": turn_input.case_owner,
            "user_message": payload.message,
            "is_voice": payload.isVoice,
            "language_hint": payload.language_hint,
            "explicit_dialect": payload.detectedDialect,
            # Explicitly reset all per-turn transient keys so checkpointers never
            # leak Turn N-1 state into Turn N (e.g., when Turn N blocks at input_guardrail).
            "normalized_french_query": None,
            "intent": "GENERAL_ORIENTATION",
            "comprehension_confidence": 1.0,
            "needs_reformulation": False,
            "reformulation_prompt": None,
            "recent_turns": [],
            "declared_facts": {},
            "rolling_summary": None,
            "history_turn_count": None,
            "active_sub_agent": "1.1_Listener",
            "routed_node": "",
            "nodes_visited": [],
            "tool_calls": [],
            "retrieved_chunks": list(payload.context_chunks or []),
            "citations": [],
            "crag_status": None,
            "has_grounding": None,
            "action_prompt": None,
            "suggested_actions": [],
            "input_blocked": False,
            "guardrail_triggered": False,
            "guardrail_action": None,
            "hitl_interrupt": None,
            "hitl_resume_payload": None,
            "outbox_events": [],
            "draft_reply": "",
            "final_reply": "",
            "provider": "",
            "model_used": "",
            "used_fallback": False,
            "started_at_ns": start_ns,
            "latency_ms": 0,
        }

        graph_config: dict[str, Any] = {
            "configurable": {
                "thread_id": resolved_thread_id,
                "request_payload": payload,
                "redis_client": redis_client,
                "db": db,
                "tool_dispatcher": tool_dispatcher,
                "action_guard": action_guard,
                "requested_tool_calls": requested_tool_calls or [],
                "stream_callback": stream_callback,
            }
        }

        is_langgraph_interrupted = False
        raw_lg_interrupts: list[Any] = []
        try:
            final_state: VisionAgentState = await self.compiled_graph.ainvoke(
                initial_state,
                config=graph_config,
            )

            raw_lg_interrupts = list(final_state.get("__interrupt__") or [])
            if not raw_lg_interrupts:
                snapshot = await self.compiled_graph.aget_state(graph_config)
                for task in snapshot.tasks or ():
                    raw_lg_interrupts.extend(getattr(task, "interrupts", ()) or ())
            is_langgraph_interrupted = bool(raw_lg_interrupts)

            if is_langgraph_interrupted:
                await self._track_active_hitl_thread(resolved_thread_id)
        finally:
            if not is_langgraph_interrupted:
                await self._release_hitl_thread(resolved_thread_id)

        reply_text = str(final_state.get("final_reply") or final_state.get("draft_reply") or "")
        sub_agent: VisionSubAgent = final_state.get("active_sub_agent", "1.1_Listener")
        detected_language = str(final_state.get("detected_language") or "fr")
        detected_dialect = final_state.get("detected_dialect", "French")
        guardrail_triggered = bool(final_state.get("guardrail_triggered", False))
        guardrail_action = final_state.get("guardrail_action")
        action_prompt: ActionPrompt | None = final_state.get("action_prompt")

        raw_hitl = final_state.get("hitl_interrupt")
        hitl_spec = HitlInterruptSpec.model_validate(raw_hitl) if raw_hitl else None

        if is_langgraph_interrupted:
            hitl_spec = _normalize_langgraph_interrupt_spec(
                raw_lg_interrupts[0],
                sub_agent=sub_agent,
                fallback_action_prompt=action_prompt,
            )
            action_prompt = hitl_spec.action_prompt or action_prompt
            raw_prompt_reply = (
                reply_text.strip()
                or hitl_spec.prompt_message.strip()
                or "Votre confirmation explicite est requise avant de poursuivre cette étape."
            )
            guard_res = check_output_guardrail(
                raw_prompt_reply,
                context_chunks=(
                    final_state.get("retrieved_chunks") or final_state.get("citations") or []
                ),
                has_rag_grounding=bool(final_state.get("has_grounding")),
                lang_code=detected_language,
                dialect=detected_dialect,
            )
            reply_text = guard_res.sanitized_text if guard_res.was_modified else raw_prompt_reply
            if guard_res.was_modified:
                guardrail_triggered = True
                guardrail_action = (
                    guard_res.guardrail_type.value
                    if guard_res.guardrail_type
                    else "OUTPUT_MODIFIED"
                )
                hitl_spec = hitl_spec.model_copy(update={"prompt_message": reply_text})

        citations = [
            ChatCitation.model_validate(c) for c in (final_state.get("citations") or [])
        ]
        elapsed_ms = int(
            final_state.get("latency_ms")
            or max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        )

        default_provider = "hitl_interrupt" if is_langgraph_interrupted else "mock"
        default_model = (
            "langgraph-hitl-checkpoint"
            if is_langgraph_interrupted
            else "smartcampus-fallback-v1"
        )

        final_candidate_status = final_state.get("candidate_status", initial_status)
        actor_stage = resolve_actor_stage(
            final_state.get("actor_role", turn_input.actor_role),
            is_authenticated=bool(
                final_state.get("is_authenticated", turn_input.is_authenticated)
            ),
        )

        tool_call_models = [
            ToolCallRecord.model_validate(rec) for rec in (final_state.get("tool_calls") or [])
        ]
        outbox_models = [
            OutboxHandoffSpec.model_validate(evt)
            for evt in (final_state.get("outbox_events") or [])
        ]

        response = ChatMessageResponse(
            session_id=resolved_session_id,
            sessionId=resolved_session_id,
            reply_text=reply_text,
            reply=reply_text,
            sub_agent=sub_agent,
            subAgent=sub_agent,
            detected_language=detected_language,
            detectedDialect=detected_dialect,
            intent=str(final_state.get("intent") or "GENERAL_ORIENTATION"),
            citations=citations,
            tool_calls=[rec.model_dump() for rec in tool_call_models],
            suggested_actions=list(final_state.get("suggested_actions") or []),
            actionPrompt=action_prompt,
            provider=str(final_state.get("provider") or default_provider),
            model_used=str(final_state.get("model_used") or default_model),
            latency_ms=elapsed_ms,
            used_fallback=bool(final_state.get("used_fallback", False)),
            comprehension_confidence=float(final_state.get("comprehension_confidence", 1.0)),
            needs_reformulation=bool(final_state.get("needs_reformulation", False)),
            reformulation_prompt=final_state.get("reformulation_prompt"),
            rolling_summary=final_state.get("rolling_summary"),
            history_turn_count=final_state.get("history_turn_count"),
            guardrail_triggered=guardrail_triggered,
            guardrail_action=guardrail_action,
            actor_stage=actor_stage,
            candidate_status=final_candidate_status,
            crag_status=final_state.get("crag_status"),
            has_grounding=final_state.get("has_grounding"),
            data_sources_used=list(final_state.get("data_sources_used") or []),
            control_loop_iterations=final_state.get("control_loop_iterations"),
        )

        return VisionTurnOutput(
            response=response,
            thread_id=resolved_thread_id,
            candidate_status=final_candidate_status,
            case_owner=str(final_state.get("case_owner") or turn_input.case_owner),
            nodes_visited=list(final_state.get("nodes_visited") or []),
            tool_calls=tool_call_models,
            hitl_interrupt=hitl_spec,
            outbox_events=outbox_models,
        )

    async def run_hitl_checkpoint(
        self,
        *,
        thread_id: str,
        interrupt_spec: HitlInterruptSpec,
        candidate_status: CandidateStatus = "AUTHENTICATED",
    ) -> dict[str, Any]:
        """Start a LangGraph `interrupt()` HITL pause checkpoint under `vision_hitl:{thread_id}`.

        Suspends execution at `await_human_confirmation` and returns the interrupt
        payload persisted in `self.checkpointer` so the UI / student / RH can confirm
        and resume via `resume_hitl_turn(thread_id=..., resume_payload=...)`.
        """
        assert_vision_status_transition_allowed(
            candidate_status,
            current_status=candidate_status,
        )
        checkpoint_tid = self._hitl_thread_id(thread_id)
        cfg = {"configurable": {"thread_id": checkpoint_tid}}
        result = await self.hitl_checkpoint_graph.ainvoke(
            {
                "thread_id": checkpoint_tid,
                "candidate_status": candidate_status,
                "interrupt_spec": interrupt_spec.model_dump(),
                "checkpoint_status": "PENDING",
                "checkpoint_approved": False,
                "outbox_events": [],
            },
            config=cfg,
        )
        snapshot = await self.hitl_checkpoint_graph.aget_state(cfg)
        interrupts = result.get("__interrupt__") or []
        if interrupts:
            await self._track_active_hitl_thread(checkpoint_tid)
        return {
            "thread_id": thread_id,
            "checkpoint_thread_id": checkpoint_tid,
            "interrupted": bool(interrupts),
            "interrupt_value": interrupts[0].value if interrupts else None,
            "next_nodes": list(snapshot.next),
            "checkpoint_status": "AWAITING_HUMAN",
        }

    async def resume_hitl_turn(
        self,
        *,
        thread_id: str,
        resume_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Resume a paused LangGraph HITL checkpoint using `Command(resume=...)`."""
        checkpoint_tid = self._hitl_thread_id(thread_id)
        cfg = {"configurable": {"thread_id": checkpoint_tid}}
        snapshot = await self.hitl_checkpoint_graph.aget_state(cfg)
        has_pending_interrupt = any(
            bool(getattr(task, "interrupts", ())) for task in (snapshot.tasks or ())
        )
        if "await_human_confirmation" not in (snapshot.next or ()) or not has_pending_interrupt:
            raise ValueError(
                f"No active paused HITL checkpoint found for thread_id='{thread_id}'. "
                f"Start a checkpoint with run_hitl_checkpoint() before resuming."
            )

        current_status = snapshot.values.get("candidate_status")
        if not isinstance(current_status, str):
            raise ValueError(
                f"Paused HITL checkpoint for thread_id='{thread_id}' is missing candidate_status."
            )

        proposed_status = resume_payload.get("target_status")
        if isinstance(proposed_status, str):
            assert_vision_status_transition_allowed(
                proposed_status,
                current_status=current_status,
                require_current_status=True,
            )

        resumed = await self.hitl_checkpoint_graph.ainvoke(
            Command(resume=resume_payload),
            config=cfg,
        )
        if not resumed.get("__interrupt__"):
            await self._release_hitl_thread(checkpoint_tid)
        return {
            "thread_id": thread_id,
            "interrupted": False,
            "checkpoint_status": resumed.get("checkpoint_status"),
            "checkpoint_approved": bool(resumed.get("checkpoint_approved", False)),
            "candidate_status": resumed.get("candidate_status"),
            "human_response": resumed.get("human_response"),
            "outbox_events": list(resumed.get("outbox_events") or []),
        }


# ---------------------------------------------------------------------------
# Singleton Supervisor Accessor
# ---------------------------------------------------------------------------

_default_vision_supervisor: VisionSupervisor | None = None


def get_default_vision_supervisor() -> VisionSupervisor:
    """Return the process-wide `VisionSupervisor` singleton wired with SA-70 tools & SA-71 guard."""
    global _default_vision_supervisor
    if _default_vision_supervisor is None:
        from app.services.agent_tools_service import (
            get_default_action_guard,
            get_default_tool_dispatcher,
        )

        _default_vision_supervisor = VisionSupervisor(
            tool_dispatcher=get_default_tool_dispatcher(),
            action_guard=get_default_action_guard(),
        )
    return _default_vision_supervisor


def reset_default_vision_supervisor() -> None:
    """Reset the singleton `VisionSupervisor` (test helper)."""
    global _default_vision_supervisor
    _default_vision_supervisor = None
