"""Optional text and vision providers using small HTTP adapters."""

import base64
import json
import os
import time
from pathlib import Path
from typing import Any, Sequence
from urllib import error as urlerror
from urllib import request

from ..config import LLMConfig
from ..errors import ErrorCode, ExtractorError


def available_llm_providers() -> tuple[str, ...]:
    """Return stable provider names exposed by the built-in adapters."""
    return ("none", "openai", "openai_compatible", "openrouter", "gemini", "ollama", "huggingface")


def llm_provider_catalog() -> list[dict[str, Any]]:
    """Return UI-safe provider metadata and configured-key status."""
    providers = [
        ("none", "No LLM", "none", None, None, []),
        ("openai", "OpenAI", "openai_compatible", "https://api.openai.com/v1", "OPENAI_API_KEY", ["gpt-4o-mini", "gpt-4.1-mini"]),
        ("openai_compatible", "OpenAI-compatible", "openai_compatible", None, None, ["model-name"]),
        ("openrouter", "OpenRouter", "openai_compatible", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", ["openai/gpt-4o-mini", "google/gemini-2.5-flash"]),
        ("gemini", "Google Gemini", "gemini", None, "GEMINI_API_KEY", ["gemini-2.5-flash", "gemini-2.5-pro"]),
        ("ollama", "Ollama (local)", "ollama", "http://localhost:11434", None, ["llama3.2", "qwen2.5vl"]),
        ("huggingface", "Hugging Face", "openai_compatible", "https://router.huggingface.co/v1", "HF_TOKEN", ["Qwen/Qwen2.5-VL-7B-Instruct"]),
    ]
    return [
        {
            "id": provider_id,
            "label": label,
            "adapter": adapter,
            "default_base_url": base_url,
            "default_api_key_env": key_env,
            "configured": provider_id == "none" or not key_env or bool(os.environ.get(key_env)),
            "model_examples": models,
        }
        for provider_id, label, adapter, base_url, key_env, models in providers
    ]


def generate(prompt: str, config: LLMConfig, *, images: Sequence[Path] = (), schema: dict[str, Any] | None = None) -> str | dict[str, Any] | None:
    """Generate optional text/JSON while keeping provider details out of callers."""
    provider = config.provider.lower()
    if not config.enabled or provider == "none":
        return None
    if provider in {"openai", "openai_compatible", "openrouter", "huggingface"}:
        return _openai(prompt, config, images, schema)
    if provider == "gemini":
        return _gemini(prompt, config, images, schema)
    if provider == "ollama":
        return _ollama(prompt, config, images)
    raise ExtractorError(
        code=ErrorCode.CONFIGURATION,
        message=f"Unknown LLM provider: {config.provider}",
        stage="visual_analysis",
        provider=config.provider,
        suggestion="Choose none, openai_compatible, gemini, or ollama.",
    )


def _key(config: LLMConfig) -> str | None:
    """Per-job key first, then the configured env var, then the provider's standard env var."""
    env = config.api_key_env or next(
        (item["default_api_key_env"] for item in llm_provider_catalog() if item["id"] == config.provider),
        None,
    )
    return config.api_key or (os.environ.get(env) if env else None)


def _post(url: str, payload: dict[str, Any], config: LLMConfig, headers: dict[str, str]) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    request_headers = {"Content-Type": "application/json", **headers}
    last_error: Exception | None = None
    attempts = config.retry_count + 1
    attempt = 0
    while attempt < attempts:
        if attempt:
            time.sleep(min(2 ** attempt, 16))  # back off: 2 s, 4 s, 8 s, 16 s
        attempt += 1
        try:
            response = request.urlopen(
                request.Request(url, data=body, headers=request_headers, method="POST"),
                timeout=config.timeout_seconds,
            )
            return json.loads(response.read().decode("utf-8"))
        except urlerror.HTTPError as exc:
            last_error = exc
            if exc.code not in {408, 429, 500, 502, 503, 504}:
                break
            if exc.code in {429, 503}:
                attempts = max(attempts, 4)  # overload and rate limits usually clear within seconds
        except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
    if isinstance(last_error, urlerror.HTTPError):
        code = ErrorCode.PROVIDER_RATE_LIMIT if last_error.code == 429 else ErrorCode.PROVIDER_BAD_RESPONSE
        raise ExtractorError(
            code=code,
            message=f"LLM provider returned HTTP {last_error.code}.",
            stage="visual_analysis",
            provider="llm",
            retryable=last_error.code in {408, 429, 500, 502, 503, 504},
            suggestion="Check the endpoint, key, quota, and provider status.",
        ) from last_error
    raise ExtractorError(
        code=ErrorCode.PROVIDER_UNAVAILABLE,
        message=f"LLM provider could not be reached: {last_error}",
        stage="visual_analysis",
        provider="llm",
        retryable=True,
        suggestion="Check the endpoint URL and network access.",
    ) from last_error


def _openai(prompt: str, config: LLMConfig, images: Sequence[Path], schema: dict[str, Any] | None) -> Any:
    base_url = config.base_url
    if not base_url and config.provider.lower() == "openai":
        base_url = "https://api.openai.com/v1"
    if not base_url or not config.model:
        raise ExtractorError(
            code=ErrorCode.CONFIGURATION,
            message="OpenAI-compatible LLMs require llm.base_url and llm.model.",
            stage="visual_analysis",
            provider="openai_compatible",
            suggestion="Set both values in the TOML configuration.",
        )
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if config.vision_enabled:
        for image in images:
            encoded = base64.b64encode(image.read_bytes()).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}})
    payload: dict[str, Any] = {
        "model": config.model,
        "messages": [{"role": "user", "content": content}],
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
    }
    if schema:
        payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "result", "schema": schema}}
    key = _key(config)
    data = _post(base_url.rstrip("/") + "/chat/completions", payload, config, {"Authorization": f"Bearer {key}"} if key else {})
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ExtractorError(
            code=ErrorCode.PROVIDER_BAD_RESPONSE,
            message="OpenAI-compatible LLM returned an unexpected response.",
            stage="visual_analysis",
            provider="openai_compatible",
            suggestion="Confirm the endpoint implements /chat/completions.",
        ) from exc
    return _parse_json_if_possible(content, schema)


def _gemini_schema(schema: Any) -> Any:
    """Convert JSON Schema to the OpenAPI subset Gemini accepts (no type lists, arrays need items)."""
    if isinstance(schema, list):
        return [_gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {key: _gemini_schema(value) for key, value in schema.items()
           if key not in {"$schema", "additionalProperties", "title"}}
    kind = out.get("type")
    if isinstance(kind, list):
        types = [item for item in kind if item != "null"]
        out["type"] = types[0] if types else "string"
        if "null" in kind:
            out["nullable"] = True
    if out.get("type") == "array" and "items" not in out:
        out["items"] = {"type": "string"}
    return out


def _gemini(prompt: str, config: LLMConfig, images: Sequence[Path], schema: dict[str, Any] | None) -> Any:
    key = _key(config)
    if not config.model or not key:
        raise ExtractorError(
            code=ErrorCode.CONFIGURATION,
            message="Gemini requires llm.model and an API key environment variable.",
            stage="visual_analysis",
            provider="gemini",
            suggestion="Set llm.model, llm.api_key_env, and the environment variable.",
        )
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if config.vision_enabled:
        for image in images:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image.read_bytes()).decode("ascii")}})
    generation = {"temperature": config.temperature, "maxOutputTokens": config.max_tokens}
    if schema:
        generation.update({"responseMimeType": "application/json", "responseSchema": _gemini_schema(schema)})
    if "flash" in config.model:
        # Flash models count "thinking" tokens against maxOutputTokens, which truncates JSON output.
        generation["thinkingConfig"] = {"thinkingBudget": 0}
    payload = {"contents": [{"parts": parts}], "generationConfig": generation}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.model}:generateContent"
    data = _post(url, payload, config, {"x-goog-api-key": key})
    try:
        content = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ExtractorError(
            code=ErrorCode.PROVIDER_BAD_RESPONSE,
            message="Gemini returned an unexpected response.",
            stage="visual_analysis",
            provider="gemini",
            suggestion="Check the model name and Gemini API response format.",
        ) from exc
    return _parse_json_if_possible(content, schema)


def _ollama(prompt: str, config: LLMConfig, images: Sequence[Path]) -> str:
    if not config.model:
        raise ExtractorError(
            code=ErrorCode.CONFIGURATION,
            message="Ollama requires llm.model.",
            stage="visual_analysis",
            provider="ollama",
            suggestion="Set llm.model to an installed Ollama model.",
        )
    base_url = config.base_url or "http://localhost:11434"
    payload = {
        "model": config.model,
        "stream": False,
        "messages": [{"role": "user", "content": prompt, "images": [base64.b64encode(image.read_bytes()).decode("ascii") for image in images]}],
        "options": {"temperature": config.temperature, "num_predict": config.max_tokens},
    }
    data = _post(base_url.rstrip("/") + "/api/chat", payload, config, {})
    try:
        return str(data["message"]["content"])
    except (KeyError, TypeError) as exc:
        raise ExtractorError(
            code=ErrorCode.PROVIDER_BAD_RESPONSE,
            message="Ollama returned an unexpected response.",
            stage="visual_analysis",
            provider="ollama",
            suggestion="Confirm Ollama is running and the model supports chat.",
        ) from exc


def _parse_json_if_possible(content: str, schema: dict[str, Any] | None) -> str | dict[str, Any]:
    if not schema:
        return content
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise ExtractorError(
            code=ErrorCode.OUTPUT_VALIDATION,
            message="The LLM response was not valid JSON for the requested schema.",
            stage="validate_output",
            provider="llm",
            suggestion="Retry with a stricter prompt or disable structured output.",
        ) from exc
