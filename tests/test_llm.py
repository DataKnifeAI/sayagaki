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
    def __init__(self, payload: dict) -> None:
        self.status_code = 200
        self._payload = payload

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

    def fake_post(url, headers, payload):
        assert payload["max_tokens"] == 4096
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
    assert len(seen) == 2
    assert seen[1]["reasoning_effort"] == "none"
    assert seen[1]["response_format"] == {"type": "json_object"}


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
