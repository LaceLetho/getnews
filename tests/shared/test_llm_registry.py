"""Tests for static LLM registry validation."""

from typing import Any

import pytest

from crypto_news_analyzer.config.llm_registry import (
    LLMRegistryError,
    validate_llm_config_payload,
)


def build_valid_llm_config() -> dict[str, Any]:
    """Build a valid config per official provider docs.
    
    Only kimi-k2.5 supports request-level thinking_level.
    Grok models and kimi-k2-thinking-turbo do NOT support thinking_level.
    """
    return {
        "model": {
            "provider": "kimi",
            "name": "kimi-k2.5",
            "options": {"thinking_level": "disabled"},
        },
        "fallback_models": [
            {
                "provider": "grok",
                "name": "grok-4-1-fast-reasoning",
                "options": {},  # Grok models do not support thinking_level
            },
            {
                "provider": "kimi",
                "name": "kimi-k2-thinking-turbo",
                "options": {},  # Always-on thinking, no request-level control
            },
        ],
        "market_model": {
            "provider": "grok",
            "name": "grok-4-1-fast-reasoning",
            "options": {},  # Grok models do not support thinking_level
        },
        "temperature": 0.5,
        "max_tokens": 150000,
        "batch_size": 500,
        "market_prompt_path": "./prompts/market_summary_prompt.md",
        "analysis_prompt_path": "./prompts/analysis_prompt.md",
        "min_surprise_score": 50,
        "cache_ttl_minutes": 240,
        "cached_messages_hours": 24,
        "enable_debug_logging": False,
    }


def test_market_summary_enabled_defaults_to_true():
    validated = validate_llm_config_payload(build_valid_llm_config())

    assert validated.market_summary_enabled is True


def test_market_summary_can_be_disabled():
    config = build_valid_llm_config()
    config["market_summary_enabled"] = False

    validated = validate_llm_config_payload(config)

    assert validated.market_summary_enabled is False


def test_market_summary_enabled_rejects_non_boolean():
    config = build_valid_llm_config()
    config["market_summary_enabled"] = "false"

    with pytest.raises(LLMRegistryError, match="market_summary_enabled"):
        validate_llm_config_payload(config)


def test_valid_config_passes_validation():
    validated = validate_llm_config_payload(build_valid_llm_config())

    assert validated.model.provider == "kimi"
    assert validated.model.name == "kimi-k2.5"
    assert validated.market_model.name == "grok-4-1-fast-reasoning"


def test_invalid_provider_name_fails():
    config = build_valid_llm_config()
    config["model"]["provider"] = "openai"

    with pytest.raises(LLMRegistryError, match="Unsupported LLM provider"):
        validate_llm_config_payload(config)


def test_unknown_model_name_is_passed_through():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "grok",
        "name": "grok-4.7-latest",
        "options": {},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.provider == "grok"
    assert validated.model.name == "grok-4.7-latest"
    assert validated.model.options["thinking_level"] == "high"


def test_omitted_thinking_level_defaults_to_high():
    validated = validate_llm_config_payload(build_valid_llm_config())

    assert validated.fallback_models[0].options["thinking_level"] == "high"
    assert validated.market_model.options["thinking_level"] == "high"


def test_deepseek_provider_and_model_name_pass_validation():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "deepseek",
        "name": "deepseek-flash",
        "options": {},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.provider == "deepseek"
    assert validated.model.name == "deepseek-flash"
    assert validated.model.options["thinking_level"] == "high"


def test_non_grok_market_model_rejected():
    config = build_valid_llm_config()
    config["market_model"] = {
        "provider": "deepseek",
        "name": "deepseek-flash",
        "options": {},
    }

    with pytest.raises(LLMRegistryError, match="llm_config.market_model"):
        validate_llm_config_payload(config)


def test_legacy_alias_fails_with_migration_message():
    config = build_valid_llm_config()
    config["model"]["name"] = "kimi-for-coding"

    with pytest.raises(LLMRegistryError, match="Migrate to an explicit Kimi model"):
        validate_llm_config_payload(config)


def test_thinking_level_is_accepted_for_any_model_name():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "grok",
        "name": "grok-4.7-latest",
        "options": {"thinking_level": "low"},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.options["thinking_level"] == "low"


def test_thinking_level_on_supported_model_passes():
    """Only kimi-k2.5 supports request-level thinking_level."""
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "kimi",
        "name": "kimi-k2.5",
        "options": {"thinking_level": "xhigh"},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.options["thinking_level"] == "xhigh"


def test_thinking_level_on_any_kimi_model_name_passes():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "kimi",
        "name": "kimi-k2-thinking-turbo",
        "options": {"thinking_level": "high"},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.name == "kimi-k2-thinking-turbo"
    assert validated.model.options["thinking_level"] == "high"


def test_unknown_option_rejected():
    config = build_valid_llm_config()
    config["model"]["options"] = {"temperature_boost": True}

    with pytest.raises(LLMRegistryError, match="unsupported keys"):
        validate_llm_config_payload(config)


def test_fallback_models_ordering_preserved():
    validated = validate_llm_config_payload(build_valid_llm_config())

    assert [model.name for model in validated.fallback_models] == [
        "grok-4-1-fast-reasoning",
        "kimi-k2-thinking-turbo",
    ]


def test_market_model_name_is_passed_through():
    config = build_valid_llm_config()
    config["market_model"] = {
        "provider": "grok",
        "name": "grok-4.7-latest",
        "options": {},
    }

    validated = validate_llm_config_payload(config)

    assert validated.market_model.name == "grok-4.7-latest"


def test_opencode_go_analysis_models_validate():
    for model_name in ["glm-5.1", "kimi-k2.5", "mimo-v2-pro", "deepseek-v4-pro"]:
        config = build_valid_llm_config()
        config["model"] = {
            "provider": "opencode-go",
            "name": model_name,
            "options": {},
        }
        config["fallback_models"] = []

        validated = validate_llm_config_payload(config)

        assert validated.model.provider == "opencode-go"
        assert validated.model.name == model_name
        assert validated.model.options["thinking_level"] == "high"


def test_opencode_go_market_model_rejected():
    config = build_valid_llm_config()
    config["market_model"] = {
        "provider": "opencode-go",
        "name": "kimi-k2.5",
        "options": {},
    }

    with pytest.raises(
        LLMRegistryError,
        match="llm_config.market_model must use provider 'grok'",
    ):
        validate_llm_config_payload(config)


def test_opencode_go_unlisted_model_names_pass_through():
    for model_name in ["glm-5", "mimo-v2-omni", "minimax-m2.5", "minimax-m2.7"]:
        config = build_valid_llm_config()
        config["model"] = {
            "provider": "opencode-go",
            "name": model_name,
            "options": {},
        }

        validated = validate_llm_config_payload(config)

        assert validated.model.name == model_name


def test_opencode_go_accepts_thinking_level_for_any_model_name():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "opencode-go",
        "name": "kimi-k2.5",
        "options": {"thinking_level": "medium"},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.options["thinking_level"] == "medium"


def test_opencode_go_deepseek_v4_pro_supports_thinking_level():
    config = build_valid_llm_config()
    config["model"] = {
        "provider": "opencode-go",
        "name": "deepseek-v4-pro",
        "options": {"thinking_level": "high"},
    }

    validated = validate_llm_config_payload(config)

    assert validated.model.provider == "opencode-go"
    assert validated.model.name == "deepseek-v4-pro"
    assert validated.model.options["thinking_level"] == "high"
