"""OpenAI-compatible client used for OpenRouter now and Billet later."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import httpx

from sayagaki.config import Settings
from sayagaki.models import ModelCall


class ChatClient(Protocol):
    def complete(
        self, *, role: str, model: str, system: str, user: str
    ) -> tuple[dict[str, Any], ModelCall]:
        """Return parsed JSON and call metadata."""


def extract_json(text: str) -> dict[str, Any]:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        raw = raw.strip()
    decoder = json.JSONDecoder()
    data, end = decoder.raw_decode(raw)
    if raw[end:].strip():
        raise ValueError("model response was not one JSON object")
    if not isinstance(data, dict):
        raise ValueError("model response was not a JSON object")
    return data


class HttpChatClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def complete(
        self, *, role: str, model: str, system: str, user: str
    ) -> tuple[dict[str, Any], ModelCall]:
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
            "reasoning_effort": self.settings.effort,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/DataKnifeAI/sayagaki",
            "X-Title": "Sayagaki",
        }
        url = self.settings.base_url.rstrip("/") + "/chat/completions"
        try:
            response = self._post(url, headers, payload)
            if response.status_code >= 400:
                payload.pop("reasoning_effort", None)
                payload.pop("response_format", None)
                response = self._post(url, headers, payload)
            response.raise_for_status()
            body = response.json()
            if _reply_unusable(body) and payload.get("reasoning_effort") not in {None, "none"}:
                # qwen can spend the whole token budget on reasoning unless effort is none.
                plain = dict(payload)
                plain["reasoning_effort"] = "none"
                plain.pop("reasoning", None)
                response = self._post(url, headers, plain)
                response.raise_for_status()
                body = response.json()
            _raise_if_truncated(body)
            content = _message_content(body)
            usage = body.get("usage") or {}
            call = ModelCall(
                role=role,
                model=model,
                ok=True,
                latency_ms=int((time.perf_counter() - started) * 1000),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                cost_usd=_usage_cost(usage),
            )
            return extract_json(content), call
        except Exception as exc:  # noqa: BLE001 - surface provider failures to the appraisal
            call = ModelCall(
                role=role,
                model=model,
                ok=False,
                latency_ms=int((time.perf_counter() - started) * 1000),
                error=str(exc)[:300],
            )
            return {}, call

    def _post(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> httpx.Response:
        with httpx.Client(timeout=self.settings.timeout_s) as client:
            return client.post(url, headers=headers, json=payload)


def _usage_cost(usage: dict[str, Any]) -> float:
    raw = usage.get("cost", usage.get("total_cost"))
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def _finish_reason(body: dict[str, Any]) -> str:
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first, dict):
        return ""
    return str(first.get("finish_reason") or "")


def _reply_unusable(body: dict[str, Any]) -> bool:
    if _finish_reason(body) == "length":
        return True
    try:
        _message_content(body)
    except ValueError:
        return True
    return False


def _raise_if_truncated(body: dict[str, Any]) -> None:
    if _finish_reason(body) == "length":
        raise ValueError("model response was truncated")


def _message_content(body: dict[str, Any]) -> str:
    choices = body.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("model response content is missing")
    return content
