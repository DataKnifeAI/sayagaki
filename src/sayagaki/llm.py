"""OpenAI-compatible client used for OpenRouter now and Billet later."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import httpx

from sayagaki.config import Settings
from sayagaki.models import ModelCall

_MAX_TOKENS = 4096
_RETRY_MAX_TOKENS = 8192
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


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


class _UsageTotals:
    def __init__(self) -> None:
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_usd = 0.0

    def add_response(self, response: httpx.Response) -> None:
        if response.status_code >= 400:
            return
        try:
            body = response.json()
        except ValueError:
            return
        if not isinstance(body, dict):
            return
        usage = body.get("usage") or {}
        if not isinstance(usage, dict):
            return
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)
        self.cost_usd += _usage_cost(usage)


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
            "max_tokens": _MAX_TOKENS,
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
        billed = _UsageTotals()
        try:
            response = self._post_with_retry(url, headers, payload, billed)
            if response.status_code >= 400:
                payload.pop("reasoning_effort", None)
                payload.pop("response_format", None)
                response = self._post_with_retry(url, headers, payload, billed)
            _raise_provider_error(response)
            body = response.json()
            if _reply_unusable(body):
                body = self._recover_unusable(url, headers, payload, body, billed)
            _raise_if_truncated(body)
            content = _message_content(body)
            call = ModelCall(
                role=role,
                model=model,
                ok=True,
                latency_ms=int((time.perf_counter() - started) * 1000),
                prompt_tokens=billed.prompt_tokens,
                completion_tokens=billed.completion_tokens,
                cost_usd=billed.cost_usd,
            )
            return extract_json(content), call
        except Exception as exc:  # noqa: BLE001 - surface provider failures to the appraisal
            call = ModelCall(
                role=role,
                model=model,
                ok=False,
                latency_ms=int((time.perf_counter() - started) * 1000),
                prompt_tokens=billed.prompt_tokens,
                completion_tokens=billed.completion_tokens,
                cost_usd=billed.cost_usd,
                error=_call_error(exc),
            )
            return {}, call

    def _recover_unusable(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        body: dict[str, Any],
        billed: _UsageTotals,
    ) -> dict[str, Any]:
        # A length stop is usually a short completion budget, not a bad request shape.
        wider = dict(payload)
        wider["max_tokens"] = _RETRY_MAX_TOKENS
        response = self._post_with_retry(url, headers, wider, billed)
        if response.status_code < 400:
            body = response.json()
            if not _reply_unusable(body):
                return body
        if payload.get("reasoning_effort") in {None, "none"}:
            return body
        # Some endpoints accept a disabled reasoning retry. GLM rejects that with 400.
        plain = dict(wider)
        plain["reasoning_effort"] = "none"
        plain.pop("reasoning", None)
        response = self._post_with_retry(url, headers, plain, billed)
        if response.status_code >= 400:
            if _reasoning_required(response):
                return body
            _raise_provider_error(response)
        return response.json()

    def _post(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> httpx.Response:
        with httpx.Client(timeout=self.settings.timeout_s) as client:
            return client.post(url, headers=headers, json=payload)

    def _post_with_retry(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        billed: _UsageTotals,
    ) -> httpx.Response:
        response = self._post(url, headers, payload)
        billed.add_response(response)
        for attempt in range(2):
            if not _retryable_status(response):
                return response
            time.sleep(0.4 * (attempt + 1))
            response = self._post(url, headers, payload)
            billed.add_response(response)
        return response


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


def _provider_message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"]).strip()[:400]
        if isinstance(error, str) and error.strip():
            return error.strip()[:400]
    text = (response.text or "").strip()
    return text[:400]


def _raise_provider_error(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    detail = _provider_message(response)
    message = f"HTTP {response.status_code}"
    if detail:
        message = f"{message}: {detail}"
    raise RuntimeError(message)


def _call_error(exc: Exception) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text[:500]


def _reasoning_required(response: httpx.Response) -> bool:
    message = _provider_message(response).lower()
    return "reasoning is mandatory" in message or "cannot be disabled" in message


def _retryable_status(response: httpx.Response) -> bool:
    if response.status_code in _TRANSIENT_STATUS:
        return True
    if response.status_code != 400:
        return False
    message = _provider_message(response).lower()
    if not message:
        return True
    permanent = (
        "not a valid model",
        "reasoning is mandatory",
        "cannot be disabled",
        "unsupported",
        "invalid",
    )
    return not any(token in message for token in permanent)
