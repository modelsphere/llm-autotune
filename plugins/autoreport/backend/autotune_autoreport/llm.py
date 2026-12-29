"""The model a report is written with: any OpenAI-compatible chat endpoint.

One request shape covers the hosted APIs that speak it and any model served
with vLLM or SGLang. No SDK: one POST to `{base_url}/chat/completions`.

`base_url: mock` answers from the facts alone, with no model: every slot gets
the facts it was given, as sentences. It exercises everything around the model
(outline, checks, assembly, the platform's check, saving) and its reports say
in their title that no model wrote them.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

MOCK = "mock"
RETRY_STATUS = {429, 502, 503, 504}
RETRY_AFTER = (5, 20, 60)  # seconds before each retry


@dataclass
class LLMConfig:
    base_url: str
    model: str
    api_key: str = ""
    temperature: float | None = None
    max_tokens: int = 64000
    json_mode: bool = True
    timeout_seconds: int = 900
    fix_rounds: int = 3
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def is_mock(self) -> bool:
        return self.base_url.strip().lower() == MOCK

    def public(self) -> dict[str, Any]:
        """What a job records about the model: never the key."""
        return {"base_url": self.base_url, "model": self.model,
                "temperature": self.temperature, "max_tokens": self.max_tokens,
                "json_mode": self.json_mode}


@dataclass
class Reply:
    text: str
    usage: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0


class LLMError(RuntimeError):
    pass


def request_body(cfg: LLMConfig, messages: list[dict[str, str]]) -> dict[str, Any]:
    body: dict[str, Any] = {"model": cfg.model, "messages": messages}
    # Sent only when set: reasoning models choose their own sampling, and some
    # refuse a temperature outright.
    if cfg.temperature is not None:
        body["temperature"] = cfg.temperature
    if cfg.max_tokens:
        body["max_tokens"] = cfg.max_tokens
    if cfg.json_mode:
        body["response_format"] = {"type": "json_object"}
    body.update(cfg.extra_body or {})
    return body


async def chat(cfg: LLMConfig, messages: list[dict[str, str]],
               mock: dict[str, Any] | None = None) -> Reply:
    """One completion. `mock` is what the mock answers from (the request's
    slots and scenarios), ignored by a real model."""
    if cfg.is_mock:
        return Reply(json.dumps(mock_answer(mock or {}), ensure_ascii=False))
    url = cfg.base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    body = request_body(cfg, messages)
    headers = {"content-type": "application/json"}
    if cfg.api_key:
        headers["authorization"] = f"Bearer {cfg.api_key}"
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=cfg.timeout_seconds) as client:
        # A gateway in front of the model answers 502/503/504 or 429 now and
        # then; one of those should not cost a job its earlier minutes.
        for attempt in range(len(RETRY_AFTER) + 1):
            try:
                resp = await client.post(url, json=body, headers=headers)
            except httpx.TransportError as exc:
                if attempt == len(RETRY_AFTER):
                    raise LLMError(f"could not reach the model at {url}: {exc}") from exc
            else:
                if resp.status_code not in RETRY_STATUS or attempt == len(RETRY_AFTER):
                    break
            await asyncio.sleep(RETRY_AFTER[attempt])
    if resp.status_code >= 400:
        raise LLMError(f"the model answered {resp.status_code}: {resp.text[:500]}")
    try:
        data = resp.json()
        choice = data["choices"][0]
        text = choice["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"unexpected answer from the model: {resp.text[:500]}") from exc
    if choice.get("finish_reason") == "length":
        raise LLMError(
            f"the model stopped at its token limit (max_tokens {cfg.max_tokens or 'unset'}) "
            "before it finished the answer; a reasoning model spends tokens on its thinking "
            "too, so raise max_tokens in the model settings")
    if not text.strip():
        raise LLMError("the model answered with no text (finish_reason "
                       f"{choice.get('finish_reason')!r})")
    usage = {k: int(v) for k, v in (data.get("usage") or {}).items() if isinstance(v, int)}
    return Reply(text, usage, round(time.monotonic() - started, 1))


def _sentences(value: Any, lang: str) -> list[str]:
    """Facts as plain sentences: every leaf as `label: value`."""
    out: list[str] = []

    def walk(v: Any, label: str) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k if not label else f"{label} {k}")
        elif isinstance(v, list):
            for x in v:
                walk(x, label)
        elif v not in (None, "", [], {}):
            text = str(v)
            if any(c.isdigit() for c in text) or lang == "en":
                sep = "：" if lang == "zh" else ": "
                out.append(f"{label.replace('_', ' ')}{sep}**{text}**" if any(
                    c.isdigit() for c in text) else f"{label.replace('_', ' ')}{sep}{text}")

    walk(value, "")
    return out


def mock_answer(request: dict[str, Any]) -> dict[str, Any]:
    lang = request.get("lang", "en")
    prefix = ("（模拟，未经模型撰写）" if lang == "zh"
              else "(Mock: written from the facts, no model.)")
    slots = {}
    for slot, facts in (request.get("slots") or {}).items():
        limit = 800 if lang == "zh" else 1500
        text = prefix
        for line in _sentences(facts, lang):
            # Keep the checks' wording rules: these are labels from the facts.
            line = (line.replace("best concurrency within slo", "level")
                    .replace("_", " ").replace("per GPU", "").replace("capacity", ""))
            if len(text) + len(line) + 2 > limit:
                break
            text += (f"{line}；" if lang == "zh" else f" {line};")
        slots[slot] = (text.rstrip("；") + "。") if lang == "zh" else (text.rstrip(";") + ".")
    scenarios = {}
    for key in request.get("scenario_keys") or []:
        scenarios[key] = (
            {"name": "模拟场景", "description": "由平台生成的占位描述。"} if lang == "zh"
            else {"name": "Mock scenario", "description": "A placeholder written by the platform."}
        )
    return {"scenarios": scenarios, "slots": slots}
