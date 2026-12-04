from typing import get_args

import pytest

from app.core.config import settings
from app.schemas.agent import VisionAgentState
from app.schemas.chat import ChatMessageRequest, VisionSubAgent
from app.services import llm_service
from app.services.subagent_configs import (
    DEFAULT_SUBAGENT_CONFIGS,
    build_default_subagent_configs,
    format_subagent_prompt,
)
from app.services.vision_supervisor import VisionSupervisor


def test_default_registry_covers_all_vision_subagents_with_explicit_instructions():
    configs = build_default_subagent_configs()

    assert set(configs) == set(get_args(VisionSubAgent))
    for sub_agent, config in configs.items():
        assert config.sub_agent == sub_agent
        assert config.role_prompt_addon.strip()
        assert isinstance(config.allowed_tools, tuple)
        assert config.output_constraints
        assert config.temperature >= 0
        assert config.max_tokens >= 64


def test_subagent_prompts_include_mandatory_output_constraints():
    required_constraints = {
        "1.2_Librarian": "source officielle",
        "1.3_Gatekeeper": "règles déterministes",
        "1.4_Reader": "0.85",
        "1.5_Advisor": "2 à 3 parcours",
        "1.6_Registrar": "consentement INPDP",
    }

    for sub_agent, config in DEFAULT_SUBAGENT_CONFIGS.items():
        prompt = format_subagent_prompt(config)
        assert config.role_prompt_addon in prompt
        assert "[CONTRAINTES DE SORTIE OBLIGATOIRES]" in prompt
        for constraint in config.output_constraints:
            assert constraint in prompt
        if sub_agent in required_constraints:
            assert required_constraints[sub_agent] in prompt


@pytest.mark.asyncio
async def test_active_subagent_prompt_and_constraints_are_injected_into_system_message(
    monkeypatch: pytest.MonkeyPatch,
):
    captured_system_messages: list[str] = []
    original_build_messages = llm_service._build_messages

    def capture_build_messages(*args, **kwargs):
        messages = original_build_messages(*args, **kwargs)
        captured_system_messages.append(messages[0]["content"])
        return messages

    monkeypatch.setattr(llm_service, "_build_messages", capture_build_messages)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")

    supervisor = VisionSupervisor()
    state: VisionAgentState = {
        "intent": "GENERAL_ORIENTATION",
        "detected_language": "fr",
        "detected_dialect": "French",
        "retrieved_chunks": [],
        "recent_turns": [],
    }

    for sub_agent, config in DEFAULT_SUBAGENT_CONFIGS.items():
        captured_system_messages.clear()
        await supervisor._generate_reply_with_provider(
            sub_agent=sub_agent,
            state=state,
            config={
                "configurable": {
                    "request_payload": ChatMessageRequest(
                        message=f"Question de test pour {sub_agent}."
                    )
                }
            },
        )

        assert len(captured_system_messages) == 1
        system_message = captured_system_messages[0]
        assert config.role_prompt_addon in system_message
        for constraint in config.output_constraints:
            assert constraint in system_message
