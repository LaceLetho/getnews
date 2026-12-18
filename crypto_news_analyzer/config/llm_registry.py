"""Static provider/model registry for LLM config validation."""

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional


class LLMRegistryError(ValueError):
    """Raised when LLM config payload is invalid."""


class ThinkingLevel(str, Enum):
    """LLM thinking level options."""

    DISABLED = "disabled"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


@dataclass
class ModelConfig:
    """Structured model selection config."""

    provider: str
    name: str
    options: Dict[str, Any]

    def __post_init__(self):
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("模型provider不能为空")

        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("模型name不能为空")

        if self.options is None:
            self.options = {}

        if not isinstance(self.options, dict):
            raise ValueError("模型options必须是对象")

        self.provider = self.provider.strip()
        self.name = self.name.strip()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class LLMConfig:
    """Structured LLM runtime config."""

    model: ModelConfig
    fallback_models: List[ModelConfig]
    market_model: ModelConfig
    temperature: float = 0.5
    batch_size: int = 10
    market_prompt_path: str = "./prompts/market_summary_prompt.md"
    analysis_prompt_path: str = "./prompts/analysis_prompt.md"
    min_surprise_score: int = 50
    cache_ttl_minutes: int = 240
    cached_messages_hours: int = 24
    enable_debug_logging: bool = False
    market_summary_enabled: bool = True

    def __post_init__(self):
        if not isinstance(self.model, ModelConfig):
            raise ValueError("llm_config.model必须是ModelConfig")

        if not isinstance(self.market_model, ModelConfig):
            raise ValueError("llm_config.market_model必须是ModelConfig")

        if self.fallback_models is None:
            self.fallback_models = []

        if not isinstance(self.fallback_models, list):
            raise ValueError("llm_config.fallback_models必须是列表")

        if not all(isinstance(model, ModelConfig) for model in self.fallback_models):
            raise ValueError("llm_config.fallback_models必须只包含ModelConfig")

        if not isinstance(self.temperature, (int, float)):
            raise ValueError("temperature必须是数字")
        self.temperature = float(self.temperature)

        if self.batch_size <= 0:
            raise ValueError("batch_size必须大于0")

        if self.min_surprise_score < 0 or self.min_surprise_score > 100:
            raise ValueError("min_surprise_score必须在0到100之间")

        if self.cache_ttl_minutes <= 0:
            raise ValueError("cache_ttl_minutes必须大于0")

        if self.cached_messages_hours <= 0:
            raise ValueError("cached_messages_hours必须大于0")

        if (
            not isinstance(self.market_prompt_path, str)
            or not self.market_prompt_path.strip()
        ):
            raise ValueError("market_prompt_path不能为空")

        if (
            not isinstance(self.analysis_prompt_path, str)
            or not self.analysis_prompt_path.strip()
        ):
            raise ValueError("analysis_prompt_path不能为空")

        if not isinstance(self.market_summary_enabled, bool):
            raise ValueError("market_summary_enabled必须是布尔值")


@dataclass(frozen=True)
class ProviderRecord:
    """Provider metadata used for auth and client construction."""

    name: str
    env_var: str
    base_url: str
    default_headers: Mapping[str, str]
    client_class: str
    web_search: str = "none"
    conversation_header_name: Optional[str] = None


@dataclass(frozen=True)
class ResolvedModelRuntime:
    """Resolved runtime metadata for a configured model."""

    config: ModelConfig
    provider: ProviderRecord

    @property
    def provider_name(self) -> str:
        return self.provider.name

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def options(self) -> Dict[str, Any]:
        return dict(self.config.options)

    def to_dict(self) -> Dict[str, Any]:
        return self.config.to_dict()


THINKING_LEVEL_VALUES = tuple(level.value for level in ThinkingLevel)
SUPPORTED_MODEL_OPTIONS = {"thinking_level"}

LEGACY_MODEL_MIGRATIONS = {
    "kimi-for-coding": (
        "kimi-for-coding has been removed. Migrate to an explicit Kimi model: "
        "kimi-k2.5, kimi-k2-turbo-preview, or kimi-k2-thinking-turbo."
    )
}

# deepseek-flash 的上下文窗口是 1M。声明 deepseek_web_search 时，服务端对单条
# user 消息另有 32768 token 上限，超限返回 "user input too long"。
MODEL_MAX_USER_INPUT_TOKENS: Dict[str, int] = {
    "deepseek-flash": 32768,
}

PROVIDERS: Dict[str, ProviderRecord] = {
    "kimi": ProviderRecord(
        name="kimi",
        env_var="KIMI_API_KEY",
        base_url="https://api.kimi.com/coding/v1",
        default_headers={"User-Agent": "claude-code/1.0"},
        client_class="openai.OpenAI",
        web_search="kimi",
    ),
    "grok": ProviderRecord(
        name="grok",
        env_var="GROK_API_KEY",
        base_url="https://api.x.ai/v1",
        default_headers={"x-grok-conv-id": "<conversation-id>"},
        client_class="openai.OpenAI",
        web_search="grok",
        conversation_header_name="x-grok-conv-id",
    ),
    "opencode-go": ProviderRecord(
        name="opencode-go",
        env_var="OPENCODE_API_KEY",
        base_url="https://opencode.ai/zen/go/v1",
        default_headers={"User-Agent": "opencode-go-client/1.0"},
        client_class="openai.OpenAI",
        web_search="none",
    ),
    "deepseek": ProviderRecord(
        name="deepseek",
        env_var="DEEPSEEK_API_KEY",
        base_url="https://api.deepseek.com",
        default_headers={},
        client_class="openai.OpenAI",
        web_search="deepseek",
    ),
}


def get_provider_record(provider: str) -> ProviderRecord:
    normalized_provider = (provider or "").strip()
    record = PROVIDERS.get(normalized_provider)
    if record is None:
        supported = ", ".join(sorted(PROVIDERS))
        raise LLMRegistryError(
            f"Unsupported LLM provider '{provider}'. Supported providers: {supported}."
        )
    return record


def build_thinking_request_fields(provider: str, thinking_level: str) -> Dict[str, Any]:
    """Map a config thinking level onto the provider's request fields."""

    level = thinking_level or ThinkingLevel.HIGH.value
    if provider == "deepseek":
        effort = "none" if level == ThinkingLevel.DISABLED.value else level
        return {"reasoning_effort": effort}
    if provider == "grok":
        if level == ThinkingLevel.DISABLED.value:
            return {}
        return {"reasoning": {"effort": level}}
    return {"thinking": {"type": level}}


def validate_model_config(payload: Any, field_name: str) -> ModelConfig:
    if not isinstance(payload, dict):
        raise LLMRegistryError(
            f"llm_config.{field_name} must be an object with provider, name, and optional options."
        )

    unknown_keys = sorted(set(payload) - {"provider", "name", "options"})
    if unknown_keys:
        raise LLMRegistryError(
            f"llm_config.{field_name} contains unsupported keys: {', '.join(unknown_keys)}."
        )

    provider = payload.get("provider", "")
    name = payload.get("name", "")
    options = payload.get("options", {})

    if not isinstance(options, dict):
        raise LLMRegistryError(f"llm_config.{field_name}.options must be an object.")

    normalized_name = str(name).strip() if isinstance(name, str) else ""
    if normalized_name in LEGACY_MODEL_MIGRATIONS:
        raise LLMRegistryError(f"llm_config.{field_name}: {LEGACY_MODEL_MIGRATIONS[normalized_name]}")

    try:
        provider_record = get_provider_record(str(provider))
    except LLMRegistryError as exc:
        raise LLMRegistryError(f"llm_config.{field_name}: {exc}") from exc

    unknown_options = sorted(set(options) - SUPPORTED_MODEL_OPTIONS)
    if unknown_options:
        raise LLMRegistryError(
            f"llm_config.{field_name}.options contains unsupported keys: {', '.join(unknown_options)}."
        )

    normalized_options = dict(options)
    thinking_level = normalized_options.get("thinking_level", ThinkingLevel.HIGH.value)
    try:
        normalized_options["thinking_level"] = ThinkingLevel(thinking_level).value
    except ValueError as exc:
        supported_levels = ", ".join(THINKING_LEVEL_VALUES)
        raise LLMRegistryError(
            f"llm_config.{field_name}.options.thinking_level must be one of: {supported_levels}."
        ) from exc

    return ModelConfig(
        provider=provider_record.name,
        name=normalized_name,
        options=normalized_options,
    )


def validate_llm_config_payload(payload: Any) -> LLMConfig:
    if not isinstance(payload, dict):
        raise LLMRegistryError("llm_config must be an object.")

    if "summary_model" in payload:
        raise LLMRegistryError(
            "llm_config.summary_model has been removed. Use llm_config.market_model for market snapshots "
            "and llm_config.fallback_models for fallback analysis models."
        )

    required_fields = {"model", "fallback_models", "market_model"}
    missing_fields = sorted(field for field in required_fields if field not in payload)
    if missing_fields:
        raise LLMRegistryError(
            f"llm_config is missing required fields: {', '.join(missing_fields)}."
        )

    fallback_payloads = payload.get("fallback_models", [])
    if not isinstance(fallback_payloads, list):
        raise LLMRegistryError("llm_config.fallback_models must be a list.")

    validated_market_model = validate_model_config(
        payload.get("market_model"), "market_model"
    )
    if validated_market_model.provider != "grok":
        raise LLMRegistryError(
            "llm_config.market_model must use provider 'grok' so market snapshots can enable "
            "web_search and x_search."
        )

    market_summary_enabled = payload.get("market_summary_enabled", True)
    if not isinstance(market_summary_enabled, bool):
        raise LLMRegistryError("llm_config.market_summary_enabled must be a boolean.")

    return LLMConfig(
        model=validate_model_config(payload.get("model"), "model"),
        fallback_models=[
            validate_model_config(item, f"fallback_models[{index}]")
            for index, item in enumerate(fallback_payloads)
        ],
        market_model=validated_market_model,
        temperature=payload.get("temperature", 0.5),
        batch_size=payload.get("batch_size", 10),
        market_prompt_path=payload.get(
            "market_prompt_path", "./prompts/market_summary_prompt.md"
        ),
        analysis_prompt_path=payload.get(
            "analysis_prompt_path", "./prompts/analysis_prompt.md"
        ),
        min_surprise_score=payload.get("min_surprise_score", 50),
        cache_ttl_minutes=payload.get("cache_ttl_minutes", 240),
        cached_messages_hours=payload.get("cached_messages_hours", 24),
        enable_debug_logging=payload.get("enable_debug_logging", False),
        market_summary_enabled=market_summary_enabled,
    )


def resolve_model_runtime(model_config: ModelConfig) -> ResolvedModelRuntime:
    """Resolve provider/model metadata for a validated model config."""

    provider_record = get_provider_record(model_config.provider)
    return ResolvedModelRuntime(
        config=model_config,
        provider=provider_record,
    )


def registry_metadata() -> Dict[str, Any]:
    """Expose registry metadata for future consumers and tests."""

    return {
        "providers": PROVIDERS,
        "thinking_levels": THINKING_LEVEL_VALUES,
    }
