import json
from pathlib import Path

import pytest

from sayagaki.config import Settings
from sayagaki.llm import HttpChatClient, extract_json


def test_extract_json_reads_one_object() -> None:
    assert extract_json('{"findings":[]}') == {"findings": []}
    assert extract_json('```json\n{"findings":[]}\n```') == {"findings": []}


def test_unterminated_json_fails() -> None:
    with pytest.raises(json.JSONDecodeError):
        extract_json('{"findings": [')


def test_non_object_json_fails() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        extract_json('["findings"]')
    with pytest.raises(ValueError, match="JSON object"):
        extract_json('"findings"')
    with pytest.raises(ValueError, match="JSON object"):
        extract_json("4")


def test_trailing_text_is_not_one_json_object() -> None:
    with pytest.raises(ValueError, match="one JSON object"):
        extract_json('{"findings":[]} extra')


class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload)

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="test",
        base_url="http://example.invalid/v1",
        scout_a="scout-a",
        scout_b="scout-b",
        adjudicator="judge",
        effort="low",
        timeout_s=5,
        max_diff_chars=4000,
        max_rounds=2,
        repo=tmp_path,
    )


def test_missing_model_content_is_a_failed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        return _FakeResponse({"choices": [{"message": {"content": None}}], "usage": {}})

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert parsed == {}
    assert call.ok is False
    assert "missing" in call.error


def test_empty_model_content_is_a_failed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        return _FakeResponse({"choices": [{"message": {"content": ""}}], "usage": {}})

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_b", model="scout-b", system="s", user="u")
    assert parsed == {}
    assert call.ok is False


def test_truncated_finish_reason_is_a_failed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))
    budgets: list[int] = []

    def fake_post(url, headers, payload):
        budgets.append(payload["max_tokens"])
        return _FakeResponse(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": '{"findings":[{"title":"cut'},
                    }
                ],
                "usage": {},
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert parsed == {}
    assert call.ok is False
    assert "truncated" in call.error
    assert budgets[0] == 4096
    assert 8192 in budgets


def test_reasoning_budget_exhaustion_retries_without_reasoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))
    seen: list[dict] = []

    def fake_post(url, headers, payload):
        seen.append(dict(payload))
        if payload.get("reasoning_effort") != "none":
            return _FakeResponse(
                {
                    "choices": [
                        {"finish_reason": "length", "message": {"content": None}}
                    ],
                    "usage": {},
                }
            )
        return _FakeResponse(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"findings":[]}'},
                    }
                ],
                "usage": {},
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_b", model="scout-b", system="s", user="u")
    assert call.ok is True
    assert parsed == {"findings": []}
    assert len(seen) == 3
    assert seen[1]["max_tokens"] == 8192
    assert seen[1]["reasoning_effort"] == "low"
    assert seen[2]["reasoning_effort"] == "none"
    assert seen[2]["response_format"] == {"type": "json_object"}


def test_empty_findings_object_is_a_valid_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        return _FakeResponse(
            {"choices": [{"message": {"content": '{"findings":[]}'}}], "usage": {}}
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert call.ok is True
    assert parsed == {"findings": []}


def test_provider_cost_is_kept_on_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        return _FakeResponse(
            {
                "choices": [{"message": {"content": '{"findings":[]}'}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3, "cost": 0.0042},
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    _parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert call.prompt_tokens == 11
    assert call.completion_tokens == 3
    assert call.cost_usd == 0.0042


def test_retry_generations_sum_provider_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))
    costs = [0.01, 0.02, 0.0042]
    idx = {"n": 0}

    def fake_post(url, headers, payload):
        n = idx["n"]
        idx["n"] += 1
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "cost": costs[n]}
        if payload.get("reasoning_effort") != "none":
            return _FakeResponse(
                {
                    "choices": [
                        {"finish_reason": "length", "message": {"content": None}}
                    ],
                    "usage": usage,
                }
            )
        return _FakeResponse(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"findings":[]}'},
                    }
                ],
                "usage": usage,
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_b", model="scout-b", system="s", user="u")
    assert parsed == {"findings": []}
    assert call.ok is True
    assert idx["n"] == 3
    assert call.cost_usd == pytest.approx(0.0342)
    assert call.prompt_tokens == 30
    assert call.completion_tokens == 6


def test_failed_call_keeps_billed_generation_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))
    idx = {"n": 0}

    def fake_post(url, headers, payload):
        n = idx["n"]
        idx["n"] += 1
        return _FakeResponse(
            {
                "choices": [
                    {"finish_reason": "length", "message": {"content": None}}
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "cost": 0.01 * (n + 1),
                },
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert parsed == {}
    assert call.ok is False
    assert "truncated" in call.error
    assert call.cost_usd == pytest.approx(0.06)
    assert call.prompt_tokens == 30
    assert call.completion_tokens == 6


def test_provider_400_keeps_the_error_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        return _FakeResponse(
            {"error": {"message": "z-ai/glm-5.3-flash is not a valid model ID", "code": 400}},
            status_code=400,
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert parsed == {}
    assert call.ok is False
    assert "not a valid model ID" in call.error


def test_mandatory_reasoning_fallback_does_not_hide_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HttpChatClient(_settings(tmp_path))

    def fake_post(url, headers, payload):
        if payload.get("reasoning_effort") == "none":
            return _FakeResponse(
                {
                    "error": {
                        "message": (
                            "Reasoning is mandatory for this endpoint "
                            "and cannot be disabled."
                        ),
                        "code": 400,
                    }
                },
                status_code=400,
            )
        return _FakeResponse(
            {
                "choices": [
                    {"finish_reason": "length", "message": {"content": None}},
                ],
                "usage": {},
            }
        )

    monkeypatch.setattr(client, "_post", fake_post)
    parsed, call = client.complete(role="scout_a", model="scout-a", system="s", user="u")
    assert parsed == {}
    assert call.ok is False
    assert "truncated" in call.error
    assert "400" not in call.error
