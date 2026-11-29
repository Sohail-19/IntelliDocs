import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from app.extraction.extractor import DraftBatch
from intellidocs_intelligence import llm
from intellidocs_intelligence.cache import CachedLLMProvider, DiskCache
from intellidocs_intelligence.llm import (
    FakeProvider,
    GeminiProvider,
    OpenAICompatibleProvider,
    provider_from_env,
)


def test_factory_selects_fake_provider() -> None:
    provider = provider_from_env({"LLM_PROVIDER": "fake", "LLM_MODEL": "local"})

    assert isinstance(provider, FakeProvider)
    assert provider.model == "local"


def test_factory_selects_gemini_provider() -> None:
    provider = provider_from_env(
        {"LLM_PROVIDER": "gemini", "LLM_MODEL": "model-a", "LLM_API_KEY": "test-key"}
    )

    assert isinstance(provider, GeminiProvider)
    assert provider.model == "model-a"


def test_factory_selects_openai_compatible_provider() -> None:
    provider = provider_from_env(
        {
            "LLM_PROVIDER": "openai_compatible",
            "LLM_MODEL": "model-b",
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://llm.example/v1",
        }
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.model == "model-b"


def test_cache_reuses_stored_value(tmp_path: Path) -> None:
    provider = FakeProvider(model="test-model", response={"answer": "cached"})
    cached_provider = CachedLLMProvider(provider, DiskCache(tmp_path))
    schema = {"type": "object"}

    first = cached_provider.generate("hello", schema)
    second = cached_provider.generate("hello", schema)

    assert first == second == {"answer": "cached"}
    assert provider.calls == 1


def test_gemini_sends_extraction_json_schema_and_reads_only_final_text(monkeypatch) -> None:
    schema = DraftBatch.model_json_schema()
    assert "$defs" in schema and "$ref" in schema["properties"]["obligations"]["items"]
    envelope = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"thought": True, "text": "private reasoning"},
                        {"text": '{"obligations":'},
                        {"text": "[]}", "thoughtSignature": "opaque"},
                    ]
                },
            }
        ]
    }
    transport = Mock(return_value=BytesIO(json.dumps(envelope).encode()))
    monkeypatch.setattr(llm, "urlopen", transport)
    provider = GeminiProvider("gemini", "configured-model", "test-key")
    result = provider.generate("private prompt", schema)
    DraftBatch.model_validate(result)
    request = transport.call_args.args[0]
    assert request.full_url.endswith("/models/configured-model:generateContent")
    assert request.get_header("X-goog-api-key") == "test-key"
    assert json.loads(request.data)["generationConfig"] == {
        "responseMimeType": "application/json",
        "responseJsonSchema": schema,
    }


@pytest.mark.parametrize("status", [400, 429])
def test_gemini_http_failure_is_safe_and_is_not_retried(monkeypatch, capsys, status) -> None:
    secret = "planted-private-value"
    failure = HTTPError("https://example.test/?key=" + secret, status, secret, {}, BytesIO())
    transport = Mock(side_effect=failure)
    monkeypatch.setattr(llm, "urlopen", transport)
    provider = GeminiProvider("gemini", "configured-model", secret)
    with pytest.raises(OSError) as caught:
        provider.generate(secret, DraftBatch.model_json_schema())
    transport.assert_called_once()
    logged = capsys.readouterr().out
    assert json.loads(logged)["http_status"] == status
    assert secret not in logged + str(caught.value)


def test_gemini_rejects_truncated_json_even_if_it_parses(monkeypatch, capsys) -> None:
    envelope = {
        "candidates": [
            {
                "finishReason": "MAX_TOKENS",
                "content": {"parts": [{"text": "{}"}]},
            }
        ]
    }
    monkeypatch.setattr(llm, "urlopen", Mock(return_value=BytesIO(json.dumps(envelope).encode())))
    with pytest.raises(OSError, match="MAX_TOKENS"):
        GeminiProvider("gemini", "model", "test-key").generate("private prompt", {})
    assert json.loads(capsys.readouterr().out)["reason"] == "MAX_TOKENS"
